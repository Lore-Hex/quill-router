"""Publishes the signed edge policy to the fast path, dark (E2 P2).

docs/design/fast-admission-e2-decide.md section 4 (the contract) and
docs/design/routing-snapshot-v1.md, "The edge policy". Imported only when
``edge_policy_publish_enabled`` is on; nothing else at runtime reads it.

The body (trusted_router/edge_policy.py) is the live control-plane facts the
edge gates on before it would answer an authorize itself: the accepted image
digests (the verified Stage D policy plus the break-glass override, the set
authorize checks a boot against), the Stage D settings, whether the settle
records are durable, the pilot's gate, the per-key in-flight limit, the
monitor key's lookup hash, the async-settle shadow cohort, the regions, the
internal-only models and the async-settle facts (admission, the edge's async
switch, this process's ticket authority and typed records), and, only when
it is not off, the pilot's key-windows mode. The manifest
(routing_snapshot_signing.py, ``EDGE_POLICY_TYP``) is signed with the routing
snapshot's key under its own ``typ``.

A body is issued at the publisher's clock and signed in the background, by
one worker at a time, never on a poll. Startup starts warming without waiting
for the first copy; an early poll may get an immediate 503 ``compiling``.
A timer renews at ``issued_at`` +30 s, halfway through the 60 s validity
window, for 30 minutes after startup or the latest poll. Polls still start
a refresh at ``refresh_at`` (+15 s) if no worker is running. This keeps
sparsely polled instances warm without signing every 15 s in the background.
The worker refreshes the Stage D policy, reads the other facts and signs.
Meanwhile every poll is served the cached copy while it is within its
``not_after`` (+60 s), or answered 503 at once: ``compiling`` while the
worker runs, ``digest-policy-unavailable`` or ``policy-error`` after it
failed (no new worker for 5 s). Once the idle window ends, timers stop; a
later poll restarts them and may see ``compiling`` if its copy has expired.
Bounded idle work and nonblocking polls cannot guarantee a warm copy after
an arbitrarily long idle period. So a signing happens at most once per
refresh interval and a poll never waits on a network round trip, holding no
threadpool token that authorize shares. The edge polls at ``refresh_at``
and trusts a body until its ``not_after``, then proxies everything to
Python. Timer-only fact sampling is every 30 s plus build latency; polls
can trigger sampling after 15 s. Delivery also depends on polling and load
balancing, so neither interval guarantees end-to-end setting propagation.

Unlike the routing snapshot there is no worker process: every fact is this
process's own live state (its settings, its Stage D policy resolver, its
store, its catalog), which is the point, and the body is a few hundred
bytes, so building and signing it costs well under a millisecond.

Except for ``accepted_image_digests``: before each signing the publisher
calls ``StageDPolicyResolver.refresh_now()`` (two HTTPS fetches per release
URL, each URL's within 5 s, and a Sigstore bundle check, together failed
after 15 s, and three watermark reads or writes), so a body's set is the
release's at ``issued_at`` (decide contract decision 17). That is at most
120 signatures and complete facts reads/hour with timer-only renewal, up
to 240/hour with frequent polls, plus the startup publication. A successful
primary-source refresh fetches two policy artifacts and verifies one bundle;
Sigstore's online TUF refresh normally adds two requests with a warm cache.
After the last poll, at most 60 refresh attempts on the successful path;
failures retry at most every 5 s within the same idle window. A refresh
takes at most ``REFRESH_BOUND_SECONDS`` (30 s, Spanner session creation
aside) and may first wait out the resolver's own in-flight one, which is
why it runs in the worker. If it fails nothing new is
signed; the cached copy is served until its ``not_after``, then polls
answer 503 ``digest-policy-unavailable`` and the edge passes every request.
With no release URL configured there is nothing to refresh and the set is
the break-glass override alone, as in authorize.

Nothing here logs or returns key material: the signing key is read from its
mounted file at construction and never leaves this process; responses carry
the body and the manifest, logs carry instants, sizes, digests and exception
classes.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel

from trusted_router.edge_policy import (
    KIND,
    LIFETIME_SECONDS,
    REFRESH_SECONDS,
    EdgePolicyV1,
    canonical_edge_policy_bytes,
)
from trusted_router.internal_model_access import internal_model_ids
from trusted_router.regions import configured_regions
from trusted_router.routing_snapshot_signing import EdgePolicySigner
from trusted_router.services.fastpath_frontdoor import records_durable
from trusted_router.services.routing_snapshot_publisher import load_signer, plane_of
from trusted_router.stage_d_policy import REFRESH_BOUND_SECONDS
from trusted_router.synthetic.funding import monitor_lookup_hash

if TYPE_CHECKING:
    from fastapi import FastAPI

    from trusted_router.config import Settings
    from trusted_router.services.async_settle import Runtime
    from trusted_router.stage_d_policy import StageDPolicyResolver

log = logging.getLogger(__name__)

RESPONSE_KIND = "tr-edge-policy-publication"
# After a failure to refresh, read the facts or sign, no attempt before this
# many seconds; the edge keeps its last good copy until that copy's not_after.
ERROR_RETRY_SECONDS = 5
# A poll that finds no valid copy while the background signing is in flight
# comes back this soon.
COMPILING_RETRY_SECONDS = 2
# Ten instances polled every 15 s globally see 150 s between round-robin
# polls. Thirty minutes also accommodates substantial load-balancer skew.
IDLE_TIMEOUT_SECONDS = 30 * 60
# Internal renewal deadline, independent of the signed +15 s poll hint.
# Leaves 30 s for a refresh; this is not a guarantee against a worker that
# takes the full 65 s deadline (nor was the previous 45 s margin).
BACKGROUND_RENEW_SECONDS = LIFETIME_SECONDS // 2
# A signing worker running longer than this is abandoned: polls stop
# reporting it as in flight and the next one starts a fresh worker. Its late
# outcome, if any, is discarded. Above its worst case: refresh_now() may wait
# out the kick worker's refresh, then run its own, each within
# REFRESH_BOUND_SECONDS (Spanner session creation aside), and reading the
# other facts and signing take milliseconds (5 s allowed). So only a worker stuck outside the refresh is
# abandoned. Its length against the body's 60 s lifetime does not matter: a
# replacement worker queues on the resolver's lock behind any refresh in
# flight, so the deadline only bounds how long polls answer "compiling", and
# past not_after the edge passes every request to Python either way.
WORKER_DEADLINE_SECONDS = 2 * REFRESH_BOUND_SECONDS + 5.0


class DigestPolicyUnavailable(Exception):
    """The Stage D policy refresh before a signing failed: sign nothing."""


class PolicyUnavailable(Exception):
    """No policy can be served now; the caller answers 503."""

    def __init__(self, status: str, retry_at: int, now: int) -> None:
        super().__init__(status)
        self.status = status
        self.retry_at = retry_at
        self.retry_after = max(1, retry_at - now)


@dataclass(frozen=True)
class Publication:
    issued_at: int
    refresh_at: int
    not_after: int
    sha256: str
    body: bytes
    manifest: str
    response: bytes

    def current(self, now: int) -> bool:
        return self.issued_at <= now < self.refresh_at


def ticket_authority(runtime: Runtime | None) -> bool:
    """Whether this process's async-settle runtime can issue a ticket: the
    authority facts ``async_settle.snapshot_projection`` answers
    ``async_eligible: false`` without (a signer, an epoch of at least 1, a
    journal region)."""
    return (runtime is not None and runtime.signer is not None and runtime.epoch >= 1
            and runtime.effective_journal_region != "")


def typed_records(typed_store: Any) -> bool:
    """The ``typed`` the gateway's async-v1 authorize branch passes to
    ``authorize_additions``: a typed billing store writing typed records."""
    return typed_store is not None and getattr(typed_store, "request_record_write_mode", "legacy") == "typed"


def admission_workspaces(settings: Settings) -> dict[str, list[str]]:
    """async_settle's optional members, the workspaces Python's admission
    covers (``Settings.async_settle_pilot_allows``), both only while
    admission is on (off covers no workspace):

    - ``admission_workspaces``: the sorted pilot set when it is non-empty
      (an empty set covers every workspace, the member absent);
    - ``admission_excluded_workspaces``: the fast-path workspaces outside the
      overlap list (``async_settle_fastpath_excluded_workspace_ids``) that the
      first member would otherwise cover, sorted, when there are any: all of
      them with no pilot set, else those it names. So the member is present
      only when it changes an answer, and a body whose pilot set leaves every
      fast-path workspace out is byte-identical to one from before the member
      existed. With a pilot set, the members ``async_settle_fastpath_excludes``
      names, so at most its 32 in all mode too
      (docs/design/fast-admission-widening.md section 9); without one, the
      explicit fast-path set's, at most 32, or in all mode the reserved list
      (``async_settle_fastpath_reserved_workspace_ids``, section 9.1), at
      most 32: every other workspace is admitted. Without edge tickets,
      the edge passes its async-v1 authorizes to Python, but for a request
      it leases itself under the leased members (``edge_leased`` below).

    Python answers a workspace they leave out as with admission off
    (``async_settle.snapshot_projection``), which the edge composes itself
    (docs/design/fast-admission-e2-g15-async.md sections 4.1 and 4.5)."""
    if not settings.async_settle_admission_enabled:
        return {}
    pilots = settings.async_settle_pilot_workspace_ids
    if pilots:
        excluded = frozenset(ws for ws in pilots if settings.async_settle_fastpath_excludes(ws))
    else:
        excluded = settings.async_settle_fastpath_excluded_workspace_ids
    return {
        **({"admission_excluded_workspaces": sorted(excluded)} if excluded else {}),
        **({"admission_workspaces": sorted(pilots)} if pilots else {}),
    }


def edge_leased(settings: Settings) -> dict[str, Any]:
    """async_settle's leased-answer members
    (docs/design/fast-admission-e2-g15-async.md, "Leased answers"), both only
    while ``fastpath_edge_async_leased`` and admission are on, so the default
    body is byte-identical to one from before them:

    - ``edge_leased``: true. The edge answers an async-v1 authorize of a
      workspace admission covers when it leases the request itself, with
      this process's answer to a leased authorization: the admission-off
      answer unless the workspace is on the overlap list
      (``Settings.async_settle_admits_request`` with ``leased=True``).
    - ``overlap_workspaces``: the overlap list's workspaces admission covers
      (``async_settle_pilot_allows``), sorted, when there are any. Their
      leased authorizations are still ticketed, so the edge passes them.
      Only covered ones, so the member is within ``admission_workspaces``
      and outside ``admission_excluded_workspaces``, one encoding per answer.

    Go's ``AsyncSettle.AdmitsLeased`` reads both and agrees with
    ``async_settle_admits_request(ws, leased=True)`` per workspace
    (fastpath/testdata/edge_policy_admission_v1.json)."""
    if not (settings.fastpath_edge_async_leased and settings.async_settle_admission_enabled):
        return {}
    overlap = sorted(ws for ws in settings.async_settle_fastpath_overlap_workspace_ids
                     if settings.async_settle_pilot_allows(ws))
    return {"edge_leased": True, **({"overlap_workspaces": overlap} if overlap else {})}


def settings_facts(
    settings: Settings, *, accepted: frozenset[str], durable: bool, internal: frozenset[str],
    ticket_authority: bool, typed_records: bool, runtime: Runtime | None = None,
) -> dict[str, Any]:
    """Every body field but the version, kind, plane and window, from these
    settings and the five live facts that are not settings."""
    return {
        "accepted_image_digests": sorted(accepted),
        "stage_d": {
            "eligibility_enabled": settings.stage_d_eligibility_enabled,
            "heartbeat_enabled": settings.stage_d_heartbeat_enabled,
            "require_heartbeat_declaration": settings.stage_d_require_heartbeat_declaration,
            "pilot_workspaces": sorted(settings.stage_d_pilot_workspaces),
        },
        "records_durable": durable,
        "fastpath_pilot_enabled": settings.fastpath_pilot_enabled,
        "fastpath_pilot_workspaces": sorted(settings.fastpath_pilot_workspace_ids),
        "fastpath_pilot_regions": sorted(settings.fastpath_pilot_region_ids),
        # Optional, together, published only in all mode
        # (docs/design/fast-admission-widening.md section 6.3): the explicit
        # list above is then empty. Absent otherwise, so the default body
        # stays byte-identical and a node before PR 3 is unaffected.
        **({"fastpath_pilot_all": True, "fastpath_pilot_exclude": sorted(settings.fastpath_pilot_exclude_ids)}
           if settings.fastpath_pilot_all else {}),
        "gateway_authorize_max_in_flight_per_key": settings.gateway_authorize_max_in_flight_per_key,
        "monitor_lookup_hash": monitor_lookup_hash(settings),
        "async_settle_shadow_policy": settings.async_settle_shadow_policy,
        "async_settle_shadow_workspaces": sorted(settings.async_settle_shadow_workspace_ids),
        "configured_regions": configured_regions(settings),
        "primary_region": settings.primary_region,
        "multi_region_enabled": settings.multi_region_enabled,
        "internal_models": sorted(internal),
        "async_settle": {
            "admission_enabled": settings.async_settle_admission_enabled,
            "edge_decide": settings.fastpath_edge_decide_async,
            "ticket_authority": ticket_authority,
            "typed_records": typed_records,
            **admission_workspaces(settings),
            **({"edge_tickets": True, **(
                {"edge_ticket_workspaces": sorted(settings.fastpath_edge_async_ticket_workspace_ids)}
                if "*" not in settings.fastpath_edge_async_ticket_workspace_ids else {}
            )} if settings.fastpath_edge_async_tickets_enabled and settings.async_settle_admission_enabled else {}),
            **edge_leased(settings),
            **({"decide_route": True}
               if settings.fastpath_edge_hosted_decide in ("shadow", "on") and settings.async_settle_decide_route else {}),
            **({"image_input": True} if settings.async_settle_image_input else {}),
        },
        # Optional, published only when not off (docs/design/
        # fast-admission-e2-key-windows.md section 5): the default body stays
        # byte-identical, so a Go node that predates the member is unaffected.
        **({} if settings.fastpath_pilot_key_windows == "off"
           else {"fastpath_pilot_key_windows": settings.fastpath_pilot_key_windows}),
        # Optional, published only when not off (docs/design/
        # fast-admission-e2-strict-keys.md section 5), for the same reason.
        **({} if settings.fastpath_pilot_strict_keys == "off"
           else {"fastpath_pilot_strict_keys": settings.fastpath_pilot_strict_keys}),
        # Optional, published only when not off (docs/design/
        # fast-admission-e2-soft-caps.md section 5), for the same reason.
        **({} if settings.fastpath_pilot_soft_caps == "off"
           else {"fastpath_pilot_soft_caps": settings.fastpath_pilot_soft_caps}),
        # Optional, published only when the edge may decide streams
        # (docs/design/fast-admission-streams.md section 5.4): its own switch,
        # the pilot's, and snapshot booking, which the lease always does, all
        # on. Absent otherwise, so the default body stays byte-identical.
        **({"fastpath_edge_streams": True} if edge_streams_on(settings) else {}),
        # Hosted decide has no stream booking prerequisite. The ordinary
        # pilot, workspace and async answer gates still apply at the edge.
        **({"fastpath_edge_hosted_decide": True} if settings.fastpath_edge_hosted_decide == "on" else {}),
        # Optional, published only while a stream's ceiling is sent beside its
        # hold (docs/design/fast-admission-streams.md section 12.4, PR 4).
        # Absent otherwise, so the default body stays byte-identical.
        **({"fastpath_stream_ceiling": True} if settings.fastpath_stream_ceiling else {}),
        # Optional, published only while a strict key with no limit may stream
        # on a lease (docs/design/fast-admission-e2-strict-keys.md section
        # 10). Absent otherwise, so the default body stays byte-identical.
        **({"fastpath_strict_streams": True} if settings.fastpath_strict_streams else {}),
        **settle_marks(settings),
        **heartbeat_marks(settings),
        **not_streaming_marks(settings),
        **messages_marks(settings),
        **edge_settles(settings, runtime),
        **edge_settle_not_streaming(settings, runtime),
        **edge_settle_messages(settings, runtime),
        **edge_heartbeats(settings),
    }


def edge_settles(settings: Settings, runtime: Runtime | None) -> dict[str, Any]:
    """The policy's optional fastpath_edge_settles member (docs/design/
    fast-admission-terminals.md section 5.1): written when fastpath_edge_settles
    and async admission are on and this process holds ticket authority (a
    signer, an epoch of at least 1 and a journal region). Absent otherwise, so
    the default body stays byte-identical and a node that predates the member is
    unaffected. While read_only is on, answer_workspaces and answer_percent are
    omitted so the edge stops answering settles while keeping what comparison
    needs."""
    if not (settings.fastpath_edge_settles and settings.async_settle_admission_enabled and ticket_authority(runtime)):
        return {}
    assert runtime is not None
    keys = [
        {"aud": key.aud, "iss": key.iss, "kid": key.kid, "public_key": key.public_key_b64url}
        for key in sorted(runtime.ticket_keys, key=lambda key: key.kid)
    ]
    named = [] if settings.read_only else sorted(settings.fastpath_edge_settle_workspace_ids)
    percent = 0 if settings.read_only else settings.fastpath_edge_settle_percent
    return {
        "fastpath_edge_settles": {
            **({"answer_percent": percent} if percent else {}),
            **({"answer_workspaces": named} if named else {}),
            **({"decide_route": True} if settings.async_settle_decide_route else {}),
            "epoch": runtime.epoch,
            "journal_region": runtime.effective_journal_region,
            "keys": keys,
        },
    }


# Match fastpath/internal/edge/heartbeat.go (maxHeartbeatBody and
# heartbeatBodyReadTimeout): withhold heartbeat answers whenever this process's
# request body limit or upload deadline differs from the edge's.
EDGE_HEARTBEAT_MAX_BODY_BYTES = 4 * 1024 * 1024
EDGE_HEARTBEAT_BODY_READ_TIMEOUT_SECONDS = 30.0


def edge_heartbeats(settings: Settings) -> dict[str, Any]:
    """The policy's optional fastpath_edge_heartbeats member (docs/design/
    fast-admission-terminals.md section 5.2, steps 13 and 14): written only
    when fastpath_edge_heartbeats is on. Absent otherwise, so the default body
    stays byte-identical and a node that predates the member is unaffected.
    While read_only is set, or the router's request body limit or upload
    deadline differs from the edge's defaults (stricter or looser), answer
    controls are omitted so the edge forwards every heartbeat to Python. The
    router's rate limit is no reason to: it counts all the gateways' calls as
    one caller's, to spare each router process, which a heartbeat that the
    edge answers never reaches, and it is on in every region."""
    if not settings.fastpath_edge_heartbeats:
        return {}
    if (
        settings.read_only
        or settings.max_request_body_bytes != EDGE_HEARTBEAT_MAX_BODY_BYTES
        or settings.request_body_read_timeout_seconds != EDGE_HEARTBEAT_BODY_READ_TIMEOUT_SECONDS
    ):
        return {"fastpath_edge_heartbeats": {}}
    named = sorted(settings.fastpath_edge_heartbeat_workspace_ids)
    return {
        "fastpath_edge_heartbeats": {
            **({"answer_percent": settings.fastpath_edge_heartbeat_percent}
               if settings.fastpath_edge_heartbeat_percent else {}),
            **({"answer_workspaces": named} if named else {}),
        },
    }


def settle_marks(settings: Settings) -> dict[str, Any]:
    """Whose settles the edge marks (docs/design/fast-admission-terminals.md
    section 4.1): the workspaces named, sorted, and the percent of all
    workspaces. Each is absent when it names none, so the default body stays
    byte-identical and a node that predates the members is unaffected."""
    named = sorted(settings.fastpath_settle_mark_workspace_ids)
    return {
        **({"fastpath_settle_mark_workspaces": named} if named else {}),
        **({"fastpath_settle_mark_percent": settings.fastpath_settle_mark_percent}
           if settings.fastpath_settle_mark_percent else {}),
    }


def heartbeat_marks(settings: Settings) -> dict[str, Any]:
    """Whose leased streams get the second mark (docs/design/
    fast-admission-terminals.md section 5.2, step 12): the workspaces named,
    sorted, and the percent of all workspaces. Each is absent when it names
    none, so the default body stays byte-identical and a node that predates
    the members is unaffected."""
    named = sorted(settings.fastpath_heartbeat_mark_workspace_ids)
    return {
        **({"fastpath_heartbeat_mark_workspaces": named} if named else {}),
        **({"fastpath_heartbeat_mark_percent": settings.fastpath_heartbeat_mark_percent}
           if settings.fastpath_heartbeat_mark_percent else {}),
    }


def not_streaming_marks(settings: Settings) -> dict[str, Any]:
    """Whose leased requests that do not stream freeze their prices and have
    their settles marked (docs/design/fast-admission-not-streaming.md section
    4, step 17). Absent at 0, so the default body stays byte-identical."""
    if not settings.fastpath_not_streaming_percent:
        return {}
    return {"fastpath_not_streaming_percent": settings.fastpath_not_streaming_percent}


def messages_marks(settings: Settings) -> dict[str, Any]:
    """Whose leased /v1/messages requests freeze their prices and have their
    settles marked (docs/design/fast-admission-messages.md section 4, step 15).
    Absent at 0, so the default body stays byte-identical."""
    if not settings.fastpath_messages_percent:
        return {}
    return {"fastpath_messages_percent": settings.fastpath_messages_percent}


def edge_settle_not_streaming(settings: Settings, runtime: Runtime | None) -> dict[str, Any]:
    """Whether the edge also answers marked settles that did not stream
    (docs/design/fast-admission-not-streaming.md section 4). Published only as
    true beside fastpath_edge_settles with answer_percent 100, so it is omitted
    while read_only is on or ticket authority is missing."""
    if not (
        settings.fastpath_edge_settle_not_streaming
        and settings.fastpath_edge_settles
        and settings.async_settle_admission_enabled
        and ticket_authority(runtime)
        and not settings.read_only
        and settings.fastpath_edge_settle_percent == 100
    ):
        return {}
    return {"fastpath_edge_settle_not_streaming": True}


def edge_settle_messages(settings: Settings, runtime: Runtime | None) -> dict[str, Any]:
    """Whether the edge also answers marked /v1/messages settles (docs/design/
    fast-admission-messages.md section 4). Published only as true beside
    fastpath_edge_settles with answer_percent 100, so it is omitted while
    read_only is on or ticket authority is missing."""
    if not (
        settings.fastpath_edge_settle_messages
        and settings.fastpath_edge_settles
        and settings.async_settle_admission_enabled
        and ticket_authority(runtime)
        and not settings.read_only
        and settings.fastpath_edge_settle_percent == 100
    ):
        return {}
    return {"fastpath_edge_settle_messages": True}


def edge_streams_on(settings: Settings) -> bool:
    """Whether the edge policy carries fastpath_edge_streams: the edge's
    switch, the pilot's streams switch and reap snapshot booking, all on."""
    return bool(
        settings.fastpath_edge_streams
        and settings.fastpath_pilot_streams
        and settings.reap_snapshot_booking_enabled
    )


def build_policy(plane: BaseModel, issued_at: int, facts: dict[str, Any]) -> EdgePolicyV1:
    """The body for a window: validated, so a fact outside the schema fails here."""
    return EdgePolicyV1.model_validate({
        "v": 1,
        "kind": KIND,
        "plane": plane.model_dump(mode="json"),
        "issued_at": issued_at,
        "refresh_at": issued_at + REFRESH_SECONDS,
        "not_after": issued_at + LIFETIME_SECONDS,
        **facts,
    })


def refreshed_accepted_image_digests(
    resolver: StageDPolicyResolver | None, settings: Settings,
) -> frozenset[str]:
    """The verified Stage D set right after a synchronous refresh, plus the
    break-glass override (``gateway._stage_d_accepted_image_digests``'s
    union). Raises DigestPolicyUnavailable when the refresh fails. With no
    resolver, or no release to refresh from, the override alone."""
    accepted: frozenset[str] = frozenset()
    if resolver is not None and resolver.release_configured():
        if not resolver.refresh_now():
            raise DigestPolicyUnavailable
        accepted = resolver.accepted_image_digests()
    return accepted | settings.stage_d_accepted_gcp_digests


class LiveFacts:
    """This process's facts, read afresh at every call (each signing)."""

    def __init__(
        self, settings: Settings, *,
        resolver: Callable[[], StageDPolicyResolver | None],
        typed_store: Callable[[], Any],
        runtime: Callable[[], Runtime | None],
    ) -> None:
        self._settings, self._resolver, self._typed_store = settings, resolver, typed_store
        self._runtime = runtime

    def __call__(self) -> dict[str, Any]:
        settings = self._settings
        accepted = refreshed_accepted_image_digests(self._resolver(), settings)
        store = self._typed_store()
        runtime = self._runtime()
        return settings_facts(
            settings,
            accepted=accepted,
            durable=records_durable(settings.settle_outbox_enabled, store),
            internal=internal_model_ids(),
            ticket_authority=ticket_authority(runtime),
            typed_records=typed_records(store),
            runtime=runtime,
        )


def _spawn_thread(run: Callable[[], None]) -> threading.Thread:
    thread = threading.Thread(target=run, name="edge-policy-sign", daemon=True)
    thread.start()
    return thread


def _schedule_refresh(delay: float, run: Callable[[], None]) -> threading.Timer:
    timer = threading.Timer(delay, run)
    timer.daemon = True
    timer.name = "edge-policy-refresh"
    timer.start()
    return timer


class EdgePolicyPublisher:
    """Signs the edge policy in the background and serves the last signed copy.

    A poll never waits on a refresh or a signature: it holds the state lock
    only to read the cache and, when the cached copy is past its
    ``refresh_at`` (or there is none), to start the single background worker.
    ``spawn`` runs the worker (a daemon thread; tests may run it inline).
    """

    def __init__(
        self, *, signer: EdgePolicySigner, plane: BaseModel,
        facts: Callable[[], dict[str, Any]], clock: Callable[[], float] = time.time,
        spawn: Callable[[Callable[[], None]], Any] = _spawn_thread,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._signer, self._plane, self._facts, self._clock = signer, plane, facts, clock
        self._spawn, self._monotonic = spawn, monotonic
        # Re-entrant: an inline worker (tests) records its outcome under the
        # lock the poll that started it holds.
        self._lock = threading.RLock()
        self._cached: Publication | None = None
        self._worker: Any = None
        self._worker_started = 0.0
        # Bumped per worker: only the latest worker's outcome is recorded.
        self._generation = 0
        self.abandoned = 0
        # After a failure, (status, until): no new worker before then.
        self._failed: tuple[str, int] = ("", 0)
        self.signatures = 0
        self.attempts = 0
        self._maintaining = False
        self._stopped = False
        self._active_until = 0.0
        self._timer: Any = None

    def start(self) -> None:
        """Warm at startup, then refresh for a bounded idle window.

        The lifespan returns without waiting for this worker.
        Construction alone does no work (facts may not yet be installed).
        """
        with self._lock:
            if self._maintaining or self._stopped:
                return
            self._maintaining = True
            self._active_until = self._monotonic() + IDLE_TIMEOUT_SECONDS
            self._maintain_locked()

    def stop(self) -> None:
        """Cancel scheduled refreshes and discard any in-flight outcome."""
        with self._lock:
            self._stopped = True
            self._generation += 1
            if self._timer is not None:
                self._timer.cancel()
                self._timer = None

    def _maintain_locked(self) -> None:
        if self._stopped or self._monotonic() >= self._active_until:
            return
        now = int(self._clock())
        cached = self._cached
        renew_at = cached.issued_at + BACKGROUND_RENEW_SECONDS if cached is not None else now
        if cached is None or not cached.issued_at <= now < renew_at:
            self._start_locked(now)
        # While a worker runs, check again after the failure backoff. The
        # timer itself never reads facts or signs and shares no request pool.
        due = now + ERROR_RETRY_SECONDS
        if cached is not None and cached.issued_at <= now < renew_at:
            due = renew_at
        elif self._failed[1] > now:
            due = self._failed[1]
        delay = min(max(1, due - self._clock()), self._active_until - self._monotonic())
        self._timer = _schedule_refresh(max(0, delay), self._refresh_due)

    def _refresh_due(self) -> None:
        with self._lock:
            self._timer = None
            self._maintain_locked()

    def current(self) -> Publication:
        """The cached publication while it is within its not_after; raises
        PolicyUnavailable at once when there is none."""
        with self._lock:
            now = int(self._clock())
            if self._maintaining and not self._stopped:
                self._active_until = self._monotonic() + IDLE_TIMEOUT_SECONDS
                if self._timer is None:
                    self._maintain_locked()
            cached = self._cached
            if cached is not None and cached.current(now):
                return cached
            self._start_locked(now)
            cached = self._cached
            if cached is not None and cached.issued_at <= now < cached.not_after:
                return cached
            if self._in_flight():
                raise PolicyUnavailable("compiling", now + COMPILING_RETRY_SECONDS, now)
            status, until = self._failed
            if status:
                raise PolicyUnavailable(status, max(until, now + 1), now)
            raise PolicyUnavailable("compiling", now + COMPILING_RETRY_SECONDS, now)

    def idle(self, timeout: float) -> bool:
        """Wait for the background worker, if any (tests and shutdown)."""
        with self._lock:
            worker = self._worker
        if worker is not None and hasattr(worker, "join"):
            worker.join(timeout)
        return not self._in_flight()

    def _in_flight(self) -> bool:
        worker = self._worker
        if worker is None or not worker.is_alive():
            return False
        if self._monotonic() - self._worker_started <= WORKER_DEADLINE_SECONDS:
            return True
        with self._lock:
            if self._worker is worker:
                # Hung (a fetch past its timeouts, a stuck verifier): abandon
                # it. The daemon thread is left to finish or not; its outcome
                # carries a stale generation and is discarded.
                self._worker, self._generation = None, self._generation + 1
                self.abandoned += 1
                log.warning("edge policy signing worker abandoned after %d s",
                            int(WORKER_DEADLINE_SECONDS))
        return False

    def _start_locked(self, now: int) -> None:
        if self._stopped or self._in_flight() or now < self._failed[1]:
            return
        self.attempts += 1
        self._generation += 1
        generation = self._generation
        self._worker_started = self._monotonic()
        self._worker = self._spawn(lambda: self._sign_in_background(generation))

    def _sign_in_background(self, generation: int) -> None:
        try:
            # The facts first: the Stage D refresh is a network round trip,
            # and issued_at is the clock after it.
            facts = self._facts()
            publication = self._publish(int(self._clock()), facts)
        except DigestPolicyUnavailable:
            # The resolver logged its failure's class.
            status = "digest-policy-unavailable"
        except Exception as exc:
            # Logged by class alone: a message could carry a setting's value.
            log.warning("edge policy publication failed: %s", type(exc).__name__)
            status = "policy-error"
        else:
            with self._lock:
                if generation == self._generation:
                    self._cached, self._failed = publication, ("", 0)
            return
        now = int(self._clock())
        with self._lock:
            if generation != self._generation:
                return
            self._failed = (status, now + ERROR_RETRY_SECONDS)
        log.warning("edge policy unavailable: %s", status)

    def _publish(self, issued_at: int, facts: dict[str, Any]) -> Publication:
        policy = build_policy(self._plane, issued_at, facts)
        body = canonical_edge_policy_bytes(policy)
        manifest = self._signer.sign(body)
        self.signatures += 1
        sha256 = hashlib.sha256(body).hexdigest()
        response = json.dumps(
            {
                "v": 1,
                "kind": RESPONSE_KIND,
                "manifest": manifest,
                "body": base64.b64encode(body).decode("ascii"),
            },
            sort_keys=True, separators=(",", ":"),
        ).encode("ascii")
        log.info("edge policy published: sha256=%s size=%d issued_at=%d",
                 sha256, len(body), issued_at)
        return Publication(
            issued_at=issued_at, refresh_at=policy.refresh_at, not_after=policy.not_after,
            sha256=sha256, body=body, manifest=manifest, response=response,
        )


def _typed_store() -> Any:
    from trusted_router.storage import STORE, typed_billing_store

    return typed_billing_store(STORE)


def build_publisher(
    settings: Settings, *,
    resolver: Callable[[], StageDPolicyResolver | None] = lambda: None,
    typed_store: Callable[[], Any] = _typed_store,
    runtime: Callable[[], Runtime | None] = lambda: None,
    facts: Callable[[], dict[str, Any]] | None = None,
    clock: Callable[[], float] = time.time,
    spawn: Callable[[Callable[[], None]], Any] = _spawn_thread,
    monotonic: Callable[[], float] = time.monotonic,
) -> EdgePolicyPublisher:
    """The publisher for this process; raises ValueError when the routing key is unusable.

    ``facts`` replaces the live facts (tests).
    """
    signer = EdgePolicySigner(load_signer(settings))
    return EdgePolicyPublisher(
        signer=signer, plane=plane_of(settings),
        facts=facts or LiveFacts(settings, resolver=resolver, typed_store=typed_store, runtime=runtime),
        clock=clock, spawn=spawn, monotonic=monotonic,
    )


def install(app: FastAPI, settings: Settings) -> None:
    """Put the publisher, or why there is none, on ``app.state``.

    The Stage D policy resolver and the async-settle runtime are read from
    ``app.state`` at each signing: both are installed after this runs.
    """
    state = app.state
    try:
        state.edge_policy_publisher = build_publisher(
            settings, resolver=lambda: getattr(state, "stage_d_policy_resolver", None),
            runtime=lambda: getattr(state, "async_settle", None),
        )
        state.edge_policy_status = "serving"
    except ValueError as exc:
        state.edge_policy_publisher = None
        state.edge_policy_status = "signer-unavailable"
        # load_signer's reasons name no key material.
        log.warning("edge policy publisher disabled: %s", exc)
        return

    @app.on_event("startup")
    async def warm() -> None:
        # Uvicorn waits for lifespan before opening its listener: warming
        # must not delay readiness or consume capacity needed by authorize.
        state.edge_policy_publisher.start()

    @app.on_event("shutdown")
    async def stop() -> None:
        state.edge_policy_publisher.stop()
