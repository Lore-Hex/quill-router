from __future__ import annotations

import asyncio
import datetime as dt
import logging
import random
import re
import threading
import time
from collections.abc import Awaitable, Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from typing import Any

import httpx
from fastapi import APIRouter, HTTPException, Request, Response
from starlette.concurrency import run_in_threadpool

from trusted_router.auth import SettingsDep
from trusted_router.config import Settings
from trusted_router.errors import api_error
from trusted_router.operational_analytics import (
    is_analytics_unavailable,
    log_analytics_unavailable,
)
from trusted_router.public_analytics_snapshots import current_public_analytics_snapshot
from trusted_router.routes.helpers import json_body
from trusted_router.routes.internal._shared import require_internal_gateway
from trusted_router.services.abuse_tripwires import run_hourly_tripwire_sweep
from trusted_router.storage import STORE, ProviderBenchmarkSample, SyntheticProbeSample
from trusted_router.storage_models import FUTURE_SAMPLE_SKEW_SECONDS, scrub_provider_error_message
from trusted_router.storage_rate_limits import InMemoryRateLimits
from trusted_router.synthetic.alerts import alert_on_failure_streak, alerts_once
from trusted_router.synthetic.cli import rotation_pass
from trusted_router.synthetic.client_watch import evaluate_client_watch, report_client_watch
from trusted_router.synthetic.components import OPS_PROBE_TYPES, sample_slo_class_ids
from trusted_router.synthetic.fleet import record_heartbeat
from trusted_router.synthetic.probes import (
    client_telemetry_canary_probe,
    gateway_billing_probe,
    gateway_fallback_probe,
    run_synthetic_once,
)
from trusted_router.synthetic.remediator import run_remediator_pass
from trusted_router.synthetic.route_health import (
    UnservedRoute,
    evaluate_account_refusals,
    evaluate_route_health,
    evaluate_unserved_routes,
    probed_routes,
    report_catalog_freshness,
    report_image_generation_failures,
    report_listed_retirements,
    report_media_route_failures,
    report_route_health,
    report_route_health_unevaluable,
    report_route_holds,
    report_stuck_price_lists,
    report_video_generation_failures,
    split_held_flags,
    trial_hold_flags,
    unreported_account_refusals,
)
from trusted_router.types import ErrorType
from trusted_router.unserved_route_hold_plan import (
    applied_unserved_route_holds,
    pending_unserved_route_hold_counts,
)

log = logging.getLogger(__name__)

_MAX_PROBE_SAMPLES_PER_REQUEST = 256
_MAX_BENCHMARK_SAMPLES_PER_REQUEST = 128
_OPERATION_LIMITS_PER_MINUTE = {
    "health": 120,
    "samples": 60,
    "benchmark": 60,
    "route_health": 6,
    # The every-pass account-refusal scope (one small read), beside the hourly
    # sweep: its own slot, so it can never 429 the full sweep at the hour.
    "account_refusals": 30,
    "remediate": 2,
    "run": 2,
}
_OPERATION_RATE_LIMITS = InMemoryRateLimits(lock=threading.RLock(), max_buckets=32)
_OPERATION_SLOTS = {
    "health": threading.BoundedSemaphore(8),
    "samples": threading.BoundedSemaphore(2),
    "benchmark": threading.BoundedSemaphore(2),
    "route_health": threading.BoundedSemaphore(1),
    "account_refusals": threading.BoundedSemaphore(1),
    "remediate": threading.BoundedSemaphore(1),
    "run": threading.BoundedSemaphore(1),
}
_BACKGROUND_RUNS: set[asyncio.Task[dict[str, Any]]] = set()
_REMEDIATOR_EXECUTOR = ThreadPoolExecutor(
    max_workers=1,
    thread_name_prefix="synthetic-remediator",
)


class _HeldOperationSlot:
    """A semaphore admission that can cross an unkillable worker thread.

    Async run tasks release their raw BoundedSemaphore in ``finally``. A
    remediator pass is different: cancelling the executor await cannot stop
    the worker. This lease lets the HTTP request return at its deadline while
    the worker retains admission until its eventual ``finally``. The
    underlying semaphore remains bounded as the guard on every real release.
    """

    def __init__(self, semaphore: threading.BoundedSemaphore) -> None:
        self._semaphore = semaphore
        self._lock = threading.Lock()
        self._released = False

    def release(self) -> bool:
        with self._lock:
            if self._released:
                return False
            self._semaphore.release()
            self._released = True
            return True


def _background_run_done(
    task: asyncio.Task[dict[str, Any]],
    slot: _HeldOperationSlot,
) -> None:
    # A task can be cancelled before its coroutine executes even one line, in
    # which case no coroutine finally block runs. The callback is the last
    # cancellation backstop for the admission.
    slot.release()
    _BACKGROUND_RUNS.discard(task)
    if task.cancelled():
        return
    error = task.exception()
    if error is not None and not isinstance(error, TimeoutError):
        log.error(
            "synthetic.background_run_failed",
            exc_info=(type(error), error, error.__traceback__),
        )


def _admit_operation(name: str) -> threading.BoundedSemaphore:
    slot = _OPERATION_SLOTS[name]
    if not slot.acquire(blocking=False):
        raise api_error(
            429,
            "Synthetic operation is already in progress",
            ErrorType.RATE_LIMITED,
            headers={"Retry-After": "1"},
        )
    hit = _OPERATION_RATE_LIMITS.hit(
        namespace="synthetic_operation",
        subject=name,
        limit=_OPERATION_LIMITS_PER_MINUTE[name],
        window_seconds=60,
    )
    if not hit.allowed:
        slot.release()
        raise api_error(
            429,
            "Synthetic operation rate limit exceeded",
            ErrorType.RATE_LIMITED,
            headers={"Retry-After": str(hit.retry_after_seconds)},
        )
    return slot


async def _run_with_held_slot(
    settings: Settings,
    body: dict[str, Any],
    slot: _HeldOperationSlot,
) -> dict[str, Any]:
    try:
        return await _run_and_record(settings, body)
    finally:
        slot.release()


async def _wait_for_run_deadline(
    run: Awaitable[dict[str, Any]],
    *,
    timeout: float,
) -> dict[str, Any]:
    """Wait for one synthetic run behind an injectable deadline boundary."""
    return await asyncio.wait_for(run, timeout=timeout)


async def _run_with_deadline(
    settings: Settings,
    body: dict[str, Any],
    slot: _HeldOperationSlot,
) -> dict[str, Any]:
    started = time.monotonic()
    try:
        return await _wait_for_run_deadline(
            _run_with_held_slot(settings, body, slot),
            timeout=settings.synthetic_run_deadline_seconds,
        )
    except TimeoutError:
        log.error(
            "synthetic.run_deadline_exceeded elapsed_seconds=%.3f pass_args=%r",
            time.monotonic() - started,
            body,
        )
        raise
    finally:
        # Covers cancellation before wait_for has started the child coroutine.
        # The child's own finally remains the normal owner; this is a no-op
        # after that release.
        slot.release()


async def _run_high_authority_with_held_slot(
    settings: Settings,
    body: dict[str, Any],
    slot: _HeldOperationSlot,
) -> dict[str, Any]:
    try:
        return await _run_high_authority_and_record(settings, body)
    finally:
        slot.release()


async def _run_high_authority_with_deadline(
    settings: Settings,
    body: dict[str, Any],
    slot: _HeldOperationSlot,
) -> dict[str, Any]:
    started = time.monotonic()
    try:
        return await _wait_for_run_deadline(
            _run_high_authority_with_held_slot(settings, body, slot),
            timeout=settings.synthetic_run_deadline_seconds,
        )
    except TimeoutError:
        log.error(
            "synthetic.run_deadline_exceeded elapsed_seconds=%.3f pass_args=%r",
            time.monotonic() - started,
            body,
        )
        raise
    finally:
        slot.release()


async def _run_and_record(settings: Settings, body: dict[str, Any]) -> dict[str, Any]:
    """Run an observer-triggered pass without any billing-gateway authority."""
    if "control_plane_base_url" in body:
        raise api_error(
            400,
            "control_plane_base_url is deployment configuration, not a request option",
            ErrorType.BAD_REQUEST,
        )
    return await _run_and_record_impl(
        settings,
        body,
        allow_gateway_probes=False,
    )


async def _run_high_authority_and_record(
    settings: Settings,
    body: dict[str, Any],
) -> dict[str, Any]:
    """Run only from the private in-process owner that already holds billing authority."""
    return await _run_and_record_impl(
        settings,
        body,
        allow_gateway_probes=True,
    )


async def _run_and_record_impl(
    settings: Settings,
    body: dict[str, Any],
    *,
    allow_gateway_probes: bool,
) -> dict[str, Any]:
    # AWS's existing EventBridge rule is the single recurring owner for its
    # observer plane. Run remediation beside (not inside every autoscaled web
    # replica's startup loop) when that authenticated scheduler asks for it.
    # The separate remediation semaphore still collapses an operator-triggered
    # pass that happens to overlap this tick.
    remediator_off = _is_true(body.get("run_remediator")) and _remediator_is_off(settings)
    remediator_task = (
        asyncio.create_task(_run_scheduled_remediator_pass(settings))
        if _is_true(body.get("run_remediator")) and not remediator_off
        else None
    )
    monitor_region = _optional_str(body.get("monitor_region"))
    # The observer credential controls cadence/options, never a destination.
    # This exact HTTPS origin is validated when Settings is constructed. A
    # request-body URL used to make the internal service send its monitor key
    # and billing gateway token to an attacker-chosen host.
    control_plane_base_url = str(
        settings.synthetic_control_plane_base_url or "https://trustedrouter.com"
    )
    try:
        samples = await run_synthetic_once(settings, monitor_region=monitor_region)
        if settings.synthetic_monitor_api_key:
            timeout = httpx.Timeout(settings.synthetic_monitor_timeout_seconds)
            # Keys never follow redirects. The configured value is validated
            # as an exact HTTPS origin, and a 3xx response is a failed canary,
            # not permission to forward credentials to another origin.
            async with httpx.AsyncClient(
                timeout=timeout,
                follow_redirects=False,
            ) as client:
                samples.append(
                    await client_telemetry_canary_probe(
                        client,
                        control_plane_base_url=control_plane_base_url,
                        monitor_region=monitor_region
                        or settings.synthetic_monitor_region
                        or settings.primary_region,
                        api_key=settings.synthetic_monitor_api_key,
                    )
                )
                if allow_gateway_probes and settings.internal_gateway_token:
                    samples.extend(
                        await gateway_billing_probe(
                            client,
                            control_plane_base_url=control_plane_base_url,
                            monitor_region=monitor_region
                            or settings.synthetic_monitor_region
                            or settings.primary_region,
                            api_key=settings.synthetic_monitor_api_key,
                            internal_token=settings.internal_gateway_token,
                            model=settings.synthetic_monitor_model,
                        )
                    )
                    samples.extend(
                        await gateway_fallback_probe(
                            client,
                            control_plane_base_url=control_plane_base_url,
                            monitor_region=monitor_region
                            or settings.synthetic_monitor_region
                            or settings.primary_region,
                            api_key=settings.synthetic_monitor_api_key,
                            internal_token=settings.internal_gateway_token,
                            model=settings.synthetic_monitor_model,
                        )
                    )
        benchmark_recorded = 0
        rotation_count = _rotation_count(body)
        if rotation_count and settings.synthetic_monitor_api_key:
            # Provider/model rotation through the gateway — REAL inference,
            # same pool mechanics as the GCP monitor CLI. Exposed via this
            # route because standalone deployments (EU) have no monitor
            # pool: their EventBridge cadence owns provider rotation.
            benchmark_samples = await rotation_pass(
                settings=settings,
                monitor_region=monitor_region
                or settings.synthetic_monitor_region
                or settings.primary_region,
                api_key=settings.synthetic_monitor_api_key,
                timeout=httpx.Timeout(settings.synthetic_monitor_timeout_seconds),
                count=rotation_count,
                rng=random.Random(),  # noqa: S311 - model selection, not cryptography
                models=_rotation_models(body),
            )
            await run_in_threadpool(_record_benchmark_samples, benchmark_samples)
            benchmark_recorded = len(benchmark_samples)
        await run_in_threadpool(_record_probe_samples, samples)
        try:
            await run_in_threadpool(_client_watch_pass, settings, samples)
        except Exception:
            log.warning("client_watch.pass_failed", exc_info=True)
        await _abuse_tripwire_pass(settings)
        result: dict[str, Any] = {
            "data": {
                "recorded": len(samples),
                "benchmark_recorded": benchmark_recorded,
                "samples": [s.public_dict() for s in samples],
            }
        }
    finally:
        remediator_decisions = (
            await remediator_task if remediator_task is not None else None
        )
    if remediator_decisions is not None:
        result["data"]["remediator_decisions"] = remediator_decisions
    if remediator_off:
        # Asked for, and refused by the kill switch: say so to a caller who is
        # looking (a detached scheduler tick never reads this).
        result["data"]["remediator_skipped"] = "remediator_mode_off"
    return result


# Set once per process so the refusal below is logged once, not on every tick.
_REMEDIATOR_OFF_LOGGED = threading.Event()


def _remediator_is_off(settings: Settings) -> bool:
    """True when TR_REMEDIATOR_MODE=off forbids a remediator pass in this process.

    "off" used to stop only the in-process loop (main.py). A scheduler that asks
    for a pass over HTTP still got one: AWS's EventBridge tick (`run_remediator`
    on /internal/synthetic/run) and GCP's scheduled worker
    (/internal/synthetic/remediate). On 2026-09-21 both AWS observers ran with
    the mode off, and a scheduled pass still read about 309 MB from DSQL every
    two minutes. An operator who turns the remediator off is stopping a cost or
    an incident, so off means off for every caller. The schedulers get an
    ordinary success with no decisions: refusing loudly would page the people
    who just pulled the switch.
    """
    if settings.remediator_mode != "off":
        return False
    if not _REMEDIATOR_OFF_LOGGED.is_set():
        _REMEDIATOR_OFF_LOGGED.set()
        log.warning(
            "synthetic.remediator_skipped reason=mode_off "
            "detail=TR_REMEDIATOR_MODE=off refuses scheduled and requested passes"
        )
    return True


def _run_remediator_with_held_slot(
    settings: Settings,
    slot: _HeldOperationSlot,
) -> int:
    try:
        record_heartbeat("scheduler:remediator", settings=settings)
        decisions = run_remediator_pass(settings)
        record_heartbeat("scheduler:remediator", settings=settings)
        return len(decisions)
    finally:
        slot.release()


# Consecutive remediator passes in this process that outlived the request
# deadline. One overrun is an expected outcome for a background tick (a slow
# analytics answer); a run of them means the pass can no longer finish.
_REMEDIATOR_OVERRUNS = 0
_REMEDIATOR_OVERRUNS_LOCK = threading.Lock()
REMEDIATOR_OVERRUN_ALERT_THRESHOLD = 3


@dataclass(frozen=True)
class RemediatorOverrun:
    """A pass outlived its request deadline; the response says what happened."""

    elapsed_seconds: float
    worker: str  # "continuing": still running, owns the slot; "abandoned": never started
    consecutive: int

    def as_data(self) -> dict[str, Any]:
        return {
            "decisions": None,
            "deadline_exceeded": True,
            "worker": self.worker,
            "elapsed_seconds": round(self.elapsed_seconds, 3),
            "consecutive_overruns": self.consecutive,
        }


def _note_remediator_finished() -> None:
    global _REMEDIATOR_OVERRUNS
    with _REMEDIATOR_OVERRUNS_LOCK:
        _REMEDIATOR_OVERRUNS = 0


def _note_remediator_overrun() -> int:
    global _REMEDIATOR_OVERRUNS
    with _REMEDIATOR_OVERRUNS_LOCK:
        _REMEDIATOR_OVERRUNS += 1
        return _REMEDIATOR_OVERRUNS


async def _run_remediator_with_deadline(
    settings: Settings,
    slot: _HeldOperationSlot,
) -> int | RemediatorOverrun:
    """Run one pass; past the deadline, answer instead of raising.

    The worker thread cannot be killed, so at the deadline the request stops
    waiting and the worker keeps running to its own end (each of its reads is
    capped, so that end is bounded) and keeps the process-local admission
    until then. The next tick in this process therefore gets 429 "already in
    progress", which the scheduler treats as a skip, instead of starting a
    second concurrent pass. A worker that never started is cancelled and its
    admission released here, because nobody else can own it.

    Real failures of the pass still raise.
    """
    started = time.monotonic()
    work = _REMEDIATOR_EXECUTOR.submit(_run_remediator_with_held_slot, settings, slot)
    worker = asyncio.wrap_future(work)
    done, _pending = await asyncio.wait(
        {worker},
        timeout=settings.synthetic_remediator_deadline_seconds,
    )
    if done:
        decisions = worker.result()  # re-raises a real failure of the pass
        _note_remediator_finished()
        return decisions
    if work.cancel():
        # Atomic: true only when the worker never started, so the admission
        # is still ours to release and no pass will run for this tick.
        slot.release()
        state = "abandoned"
    else:
        state = "continuing"
    consecutive = _note_remediator_overrun()
    overrun = RemediatorOverrun(
        elapsed_seconds=time.monotonic() - started,
        worker=state,
        consecutive=consecutive,
    )
    message = (
        "synthetic.remediator_deadline_exceeded elapsed_seconds=%.3f "
        "worker=%s consecutive=%d"
    )
    args = (overrun.elapsed_seconds, overrun.worker, consecutive)
    if consecutive >= REMEDIATOR_OVERRUN_ALERT_THRESHOLD:
        # Repeated overruns mean the pass cannot finish (an analytics outage,
        # or work that outgrew the deadline): an ERROR, which reaches Sentry.
        log.error(message + " repeated=true", *args)
    else:
        log.warning(message, *args)
    return overrun


async def _run_scheduled_remediator_pass(settings: Settings) -> int | None:
    """Run the EventBridge-owned pass without sacrificing its synthetic tick."""
    try:
        slot = _HeldOperationSlot(_admit_operation("remediate"))
    except HTTPException:
        log.warning("scheduled remediator skipped because another pass owns the slot")
        return None
    try:
        # Keep the bounded pass in one worker dispatch. A detached request may
        # be cancelled while TestClient (or the server) tears down its event
        # loop; separate threadpool awaits allowed that cancellation to land
        # after the first heartbeat and before remediation was dispatched.
        result = await _run_remediator_with_deadline(settings, slot)
        return None if isinstance(result, RemediatorOverrun) else result
    except Exception:
        # A remediation read/decision failure must remain visible, but it must
        # not discard the independent synthetic results from the same tick.
        log.exception("scheduled remediator pass failed")
        return None


async def run_synthetic_pass(settings: Settings, *, rotation_count: int = 0) -> dict[str, Any]:
    """One synthetic pass, for callers that are not an HTTP request.

    The in-process scheduler (main.py) uses this so a cloud without its own
    scheduler still gets a monitor. Same code path as the route, so the two
    cannot drift into measuring different things.
    """
    semaphore = _OPERATION_SLOTS["run"]
    if not semaphore.acquire(blocking=False):
        log.info("synthetic.pass_skipped_already_running")
        return {"data": {"scheduled": False, "reason": "already_running"}}
    slot = _HeldOperationSlot(semaphore)
    body: dict[str, Any] = {"rotation_count": rotation_count} if rotation_count else {}
    return await _run_high_authority_with_deadline(settings, body, slot)


def register(router: APIRouter) -> None:
    @router.get("/internal/synthetic/health")
    def synthetic_health(request: Request, settings: SettingsDep) -> dict[str, Any]:
        require_internal_gateway(request, settings)
        slot = _admit_operation("health")
        try:
            return {
                "data": {
                    "status": "ok",
                    "monitor_region": settings.synthetic_monitor_region
                    or settings.primary_region,
                }
            }
        finally:
            slot.release()

    @router.post("/internal/synthetic/samples")
    async def synthetic_samples(request: Request, settings: SettingsDep) -> dict[str, Any]:
        require_internal_gateway(request, settings)
        slot = _admit_operation("samples")
        try:
            body = await json_body(request)
            raw_samples = body.get("samples", [body])
            if not isinstance(raw_samples, list):
                raise api_error(400, "samples must be an array", ErrorType.BAD_REQUEST)
            if len(raw_samples) > _MAX_PROBE_SAMPLES_PER_REQUEST:
                raise api_error(
                    400,
                    f"samples may contain at most {_MAX_PROBE_SAMPLES_PER_REQUEST} items",
                    ErrorType.BAD_REQUEST,
                )
            samples = [_sample_from_body(item) for item in raw_samples]
            # Offload the blocking storage writes so a slow write never stalls the
            # shared event loop; still awaited so `recorded` stays truthful.
            await run_in_threadpool(_record_probe_samples, samples)
            await run_in_threadpool(report_image_generation_failures, samples)
            await run_in_threadpool(report_video_generation_failures, samples)
            await run_in_threadpool(report_media_route_failures, samples)
            # The GCP monitor is a Cloud Run Job (synthetic.cli) that posts its
            # samples here; it never runs _run_and_record. Evaluate the client
            # watch on THIS side, where STORE and the ClickHouse reader live, so
            # the invisible-outage / stale alerts fire on every cloud's pass.
            try:
                await run_in_threadpool(_client_watch_pass, settings, samples)
            except Exception:
                log.warning("client_watch.pass_failed", exc_info=True)
            await _abuse_tripwire_pass(settings)
            return {"data": {"recorded": len(samples)}}
        finally:
            slot.release()

    @router.post("/internal/synthetic/benchmark")
    async def synthetic_benchmark(request: Request, settings: SettingsDep) -> dict[str, Any]:
        # Ingest for provider/model rotation-probe samples. Distinct from
        # /samples (which feeds the /status router-health SLO): these are
        # ProviderBenchmarkSamples that join the same per-provider/model
        # performance store as organic production traffic.
        require_internal_gateway(request, settings)
        slot = _admit_operation("benchmark")
        try:
            body = await json_body(request)
            raw_samples = body.get("samples", [body])
            if not isinstance(raw_samples, list):
                raise api_error(400, "samples must be an array", ErrorType.BAD_REQUEST)
            if len(raw_samples) > _MAX_BENCHMARK_SAMPLES_PER_REQUEST:
                raise api_error(
                    400,
                    "samples may contain at most "
                    f"{_MAX_BENCHMARK_SAMPLES_PER_REQUEST} items",
                    ErrorType.BAD_REQUEST,
                )
            samples = [_benchmark_from_body(item) for item in raw_samples]
            await run_in_threadpool(_record_benchmark_samples, samples)
            return {"data": {"recorded": len(samples)}}
        finally:
            slot.release()

    @router.post("/internal/synthetic/route-health")
    async def synthetic_route_health(request: Request, settings: SettingsDep) -> dict[str, Any]:
        require_internal_gateway(request, settings)
        fast = request.query_params.get("scope") == "account_refusals"
        slot = _admit_operation("account_refusals" if fast else "route_health")
        try:
            if fast:
                # Between hourly sweeps: only the account-refusal rule, from
                # its own small read, so a refused provider account alerts
                # within minutes. Analytics trouble is the full sweep's to
                # report; here it only means no fast evidence this pass.
                try:
                    refusals = await run_in_threadpool(evaluate_account_refusals, STORE)
                except Exception as exc:
                    if not is_analytics_unavailable(exc):
                        raise
                    log_analytics_unavailable(log, "synthetic_account_refusals", exc)
                    return {"data": {"flagged": [], "evaluated": False,
                                     "reason": "analytics_unavailable"}}
                await run_in_threadpool(
                    _report_once, report_route_health, unreported_account_refusals(refusals),
                )
                return {"data": {"flagged": [asdict(flag) for flag in refusals],
                                 "evaluated": True, "scope": "account_refusals"}}
            # Two regional monitors post every full sweep, each to its own
            # regional instance, and both evaluate. Every alert either raises
            # is claimed per fingerprint and hour in this deployment's store,
            # so each is emitted once per sweep by whichever reaches it first.
            await run_in_threadpool(_report_once, report_catalog_freshness)
            await run_in_threadpool(_report_once, report_stuck_price_lists)
            await run_in_threadpool(_report_once, report_listed_retirements)
            try:
                flags = await run_in_threadpool(evaluate_route_health, STORE)
            except Exception as exc:
                if not is_analytics_unavailable(exc):
                    raise
                # Blind, not healthy: no route was evaluated. Say so in the
                # body and raise one grouped alert instead of a 500 per pass.
                log_analytics_unavailable(log, "synthetic_route_health", exc)
                await run_in_threadpool(_report_once, report_route_health_unevaluable, exc)
                return {
                    "data": {
                        "flagged": [],
                        "evaluated": False,
                        "reason": "analytics_unavailable",
                    }
                }
            held, applied, hold_counts = await run_in_threadpool(_route_holds)
            flags = [*flags, *trial_hold_flags(flags, held)]
            paging, holding = split_held_flags(flags, held, applied)
            await run_in_threadpool(_report_once, report_route_health, paging)
            if holding:
                # Claimed per hold episode, not per hour: the route keeps
                # arriving here until its hold deploys (report_route_holds).
                await run_in_threadpool(
                    _report_episode_once, report_route_holds, holding, held, hold_counts,
                )
            return {"data": {"flagged": [asdict(flag) for flag in flags], "evaluated": True}}
        finally:
            slot.release()

    @router.post("/internal/synthetic/remediate")
    async def synthetic_remediate(
        request: Request, settings: SettingsDep, response: Response
    ) -> dict[str, Any]:
        """Run one remediation pass under request CPU.

        GCP's scheduled synthetic worker calls this endpoint. Publishing the
        heartbeat before detection gives the pass read-your-write liveness
        even while the durable analytics copy catches up.
        """
        require_internal_gateway(request, settings)
        if _remediator_is_off(settings):
            # Checked before admission: a switched-off remediator must not
            # hold the slot or spend the rate limit either. The count keeps
            # the response shape the scheduled worker requires.
            return {"data": {"decisions": 0, "skipped": "remediator_mode_off"}}
        slot = _HeldOperationSlot(_admit_operation("remediate"))
        result = await _run_remediator_with_deadline(settings, slot)
        if isinstance(result, RemediatorOverrun):
            # An overrun is an expected outcome of a background tick, not a
            # server error: 202 says the pass was accepted but not finished.
            response.status_code = 202
            return {"data": result.as_data()}
        return {"data": {"decisions": result}}

    @router.post("/internal/synthetic/run")
    async def synthetic_run(
        request: Request, settings: SettingsDep, response: Response
    ) -> dict[str, Any]:
        require_internal_gateway(request, settings)
        slot = _HeldOperationSlot(_admit_operation("run"))
        try:
            body = await json_body(request)
        except BaseException:
            slot.release()
            raise
        # Fire-and-forget mode for schedulers with a short response
        # deadline. EventBridge API destinations give up waiting after
        # ~5s; a full probe pass takes 10-17s (longer with rotation), so
        # EVERY tick was recorded as a FailedInvocation even though the
        # app completed the run and returned 200. The scheduler retries,
        # then EventBridge gives up on the connection entirely — and
        # nothing on the service side reports any of it, because from the
        # app's point of view every request succeeded.
        #
        # With detach=true we acknowledge immediately and run the pass on
        # the event loop. `recorded` is then unknowable at response time,
        # so we do not pretend: the body says scheduled, not recorded.
        if _is_true(body.get("detach")):
            try:
                task = asyncio.create_task(_run_with_deadline(settings, body, slot))
            except Exception:
                slot.release()
                raise
            _BACKGROUND_RUNS.add(task)
            task.add_done_callback(lambda done: _background_run_done(done, slot))
            response.status_code = 202
            return {"data": {"scheduled": True}}
        return await _run_with_deadline(settings, body, slot)


def _sweep_hour(now: dt.datetime | None = None) -> str:
    return (now or dt.datetime.now(dt.UTC)).astimezone(dt.UTC).strftime("%Y-%m-%dT%H")


def _claim_alert(fingerprint: list[str]) -> bool:
    """True for the first instance to emit this fingerprint this hour."""
    key = f"{'|'.join(fingerprint)}@{_sweep_hour()}"
    return STORE.record_webhook_event_once("route-health-alert", key)


def _report_once(report: Callable[..., Any], *args: Any) -> Any:
    with alerts_once(_claim_alert):
        return report(*args)


def _claim_episode_alert(claim_key: list[str]) -> bool:
    """True for the first instance ever to emit this claim key. The caller
    puts the episode (and anything else that should alert again) in the key
    through ops_alert's claim_detail; no hour is added."""
    return STORE.record_webhook_event_once("route-health-alert", "|".join(claim_key))


def _report_episode_once(report: Callable[..., Any], *args: Any) -> Any:
    with alerts_once(_claim_episode_alert):
        return report(*args)


def _route_holds() -> tuple[
    dict[tuple[str, str], UnservedRoute], frozenset[tuple[str, str]], dict[tuple[str, str], int],
]:
    """(routes the next price refresh will hold, with their evidence; routes
    the deployed manifests hold now; the hold count each pending hold would
    carry, above 1 for an escalated repeat hold).

    Pending: the /route-health/unserved.json evidence, less any route the
    refresh's provider and route caps would refuse on the deployed manifests.
    Unreadable evidence holds nothing, so every flag keeps paging. Applied:
    unexpired unserved-route holds in the deployed manifests; unreadable
    manifests count as none."""
    held: dict[tuple[str, str], UnservedRoute] = {}
    counts: dict[tuple[str, str], int] = {}
    try:
        evidence = {(route.provider, route.model): route for route in evaluate_unserved_routes(STORE)}
        last_failures = {
            key: dt.datetime.fromisoformat(route.last_failure_at.replace("Z", "+00:00"))
            for key, route in evidence.items()
        }
        counts = pending_unserved_route_hold_counts(
            set(evidence), served=probed_routes(), last_failures=last_failures,
            trials={
                key: dt.datetime.fromisoformat(route.trial_lifted_at.replace("Z", "+00:00"))
                for key, route in evidence.items() if route.trial_only
            },
        )
        held = {route: evidence[route] for route in counts}
    except Exception:  # noqa: BLE001 - no evidence means page as before, never "held"
        log.warning("synthetic_route_health.hold_evidence_unavailable", exc_info=True)
    applied: frozenset[tuple[str, str]] = frozenset()
    try:
        applied = frozenset(applied_unserved_route_holds())
    except Exception:  # noqa: BLE001 - unreadable means page as before, never "held"
        log.warning("synthetic_route_health.applied_holds_unavailable", exc_info=True)
    return held, applied, counts


def _record_probe_samples(samples: list[SyntheticProbeSample]) -> None:
    for sample in samples:
        STORE.record_synthetic_probe_sample(sample)
        # After recording, so the streak query sees this sample. Swallows its
        # own exceptions — alerting must never break probe ingestion.
        alert_on_failure_streak(STORE, sample)


def _record_benchmark_samples(samples: list[ProviderBenchmarkSample]) -> None:
    for sample in samples:
        STORE.record_provider_benchmark(sample)


# How long a monitor tick waits for the abuse sweep. The monitor gives up on the
# whole request at 30 s, and one stuck store read can last 20.
ABUSE_SWEEP_WAIT_SECONDS = 10.0
_ABUSE_SWEEPS: set[asyncio.Task[None]] = set()


async def _abuse_tripwire_pass(settings: Settings) -> None:
    """One hourly abuse sweep riding the monitor tick; never fails or holds the
    tick. A slow sweep keeps running in its thread after the tick moves on."""
    task = asyncio.create_task(_abuse_sweep(settings))
    _ABUSE_SWEEPS.add(task)
    task.add_done_callback(_ABUSE_SWEEPS.discard)
    _, running = await asyncio.wait({task}, timeout=ABUSE_SWEEP_WAIT_SECONDS)
    if running:
        log.warning("abuse_tripwire.pass_still_running")


async def _abuse_sweep(settings: Settings) -> None:
    try:
        await run_in_threadpool(run_hourly_tripwire_sweep, settings, STORE)
    except Exception:
        log.warning("abuse_tripwire.pass_failed", exc_info=True)


def _client_watch_pass(settings: Settings, samples: list[SyntheticProbeSample]) -> None:
    if not settings.client_events_enabled:
        return
    if not (
        settings.operational_analytics_clickhouse_url
        and settings.operational_analytics_clickhouse_password
    ):
        return
    reader = getattr(STORE, "public_analytics_snapshot", None)
    if not callable(reader):
        return
    snapshot = current_public_analytics_snapshot("client_reliability", reader=reader)
    router_core_samples = [
        sample
        for sample in samples
        if sample.probe_type not in OPS_PROBE_TYPES
        and "router_core" in sample_slo_class_ids(sample)
    ]
    router_core_up = bool(router_core_samples) and all(
        sample.status == "up" for sample in router_core_samples
    )
    alerts = evaluate_client_watch(
        snapshot,
        router_core_up=router_core_up,
        now=dt.datetime.now(dt.UTC),
    )
    report_client_watch(alerts, settings=settings)


def _sample_from_body(body: Any) -> SyntheticProbeSample:
    if not isinstance(body, dict):
        raise api_error(400, "sample must be an object", ErrorType.BAD_REQUEST)
    kwargs: dict[str, Any] = {
        "id": str(body.get("id") or ""),
        "probe_type": str(body.get("probe_type") or ""),
        "target": str(body.get("target") or ""),
        "target_url": str(body.get("target_url") or ""),
        "monitor_region": str(body.get("monitor_region") or ""),
        "target_region": _optional_str(body.get("target_region")),
        "status": str(body.get("status") or ""),
        "latency_milliseconds": _optional_int(body.get("latency_milliseconds")),
        "ttfb_milliseconds": _optional_int(body.get("ttfb_milliseconds")),
        "dns_milliseconds": _optional_int(body.get("dns_milliseconds")),
        "tcp_connect_milliseconds": _optional_int(body.get("tcp_connect_milliseconds")),
        "tls_handshake_milliseconds": _optional_int(body.get("tls_handshake_milliseconds")),
        "gateway_processing_milliseconds": _optional_int(
            body.get("gateway_processing_milliseconds")
        ),
        "connection_reused": body.get("connection_reused")
        if isinstance(body.get("connection_reused"), bool)
        else None,
        "protocol": _optional_str(body.get("protocol")),
        "http_status": _optional_int(body.get("http_status")),
        "error_type": _optional_str(body.get("error_type")),
        "provider": _optional_str(body.get("provider")),
        "model": _optional_str(body.get("model")),
        "selected_provider": _optional_str(body.get("selected_provider")),
        "selected_model": _optional_str(body.get("selected_model")),
        "generation_id": _optional_str(body.get("generation_id")),
        "attestation_digest": _optional_str(body.get("attestation_digest")),
        "source_commit": _optional_str(body.get("source_commit")),
        "cost_microdollars": int(body.get("cost_microdollars") or 0),
        "output_match": body.get("output_match")
        if isinstance(body.get("output_match"), bool)
        else None,
    }
    if body.get("created_at"):
        created_at = str(body["created_at"])
        # Ingest is the boundary: a future-dated sample is poison, not
        # data. One accepted year-7748 row permanently disabled the
        # staleness detector (it defined "latest" forever); storage and
        # status now also guard, but rejecting here keeps the poison out
        # of the store entirely instead of merely filtered on read.
        try:
            created = dt.datetime.fromisoformat(created_at.replace("Z", "+00:00"))
        except ValueError:
            raise api_error(
                400, "created_at is not a valid timestamp", ErrorType.BAD_REQUEST
            ) from None
        if created.tzinfo is None:
            created = created.replace(tzinfo=dt.UTC)
        skew = (created - dt.datetime.now(dt.UTC)).total_seconds()
        if skew > FUTURE_SAMPLE_SKEW_SECONDS:
            raise api_error(
                400,
                f"created_at is {int(skew)}s in the future (max {FUTURE_SAMPLE_SKEW_SECONDS}s)",
                ErrorType.BAD_REQUEST,
            )
        kwargs["created_at"] = created_at
    for field in ("id", "probe_type", "target", "target_url", "monitor_region", "status"):
        if not kwargs[field]:
            raise api_error(400, f"{field} is required", ErrorType.BAD_REQUEST)
    return SyntheticProbeSample(**kwargs)


# A subset of RFC 3339: YYYY-MM-DDTHH:MM:SS, up to six fractional digits, then
# Z or +HH:MM/-HH:MM with minutes 00-59. fromisoformat checks the date, the
# time and the offset's hours.
_BENCHMARK_CREATED_AT = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]{1,6})?"
    r"(Z|[+-][0-9]{2}:[0-5][0-9])"
)


def _benchmark_from_body(body: Any) -> ProviderBenchmarkSample:
    if not isinstance(body, dict):
        raise api_error(400, "sample must be an object", ErrorType.BAD_REQUEST)
    kwargs: dict[str, Any] = {
        "id": str(body.get("id") or ""),
        "model": str(body.get("model") or ""),
        "provider": str(body.get("provider") or ""),
        "provider_name": str(body.get("provider_name") or ""),
        "status": str(body.get("status") or ""),
        "usage_type": str(body.get("usage_type") or "Credits"),
        "streamed": bool(body.get("streamed", False)),
        "input_tokens": int(body.get("input_tokens") or 0),
        "output_tokens": int(body.get("output_tokens") or 0),
        "total_cost_microdollars": int(body.get("total_cost_microdollars") or 0),
        "speed_tokens_per_second": _optional_float(body.get("speed_tokens_per_second")),
        "elapsed_milliseconds": _optional_int(body.get("elapsed_milliseconds")),
        "first_token_milliseconds": _optional_int(body.get("first_token_milliseconds")),
        "ttfb_milliseconds": _optional_int(body.get("ttfb_milliseconds")),
        "finish_reason": _optional_str(body.get("finish_reason")),
        "error_type": _optional_str(body.get("error_type")),
        "error_status": _optional_int(body.get("error_status")),
        # Scrub server-side too: the probe already redacts, but the ingest
        # boundary must not trust any internal caller with key-shaped material.
        "error_message": scrub_provider_error_message(
            _optional_str(body.get("error_message")) or ""
        )[:300]
        or None,
        "region": _optional_str(body.get("region")),
        # This ingest is the synthetic rotation path; default provenance is
        # synthetic (the probe also sets it explicitly).
        "source": str(body.get("source") or "synthetic"),
    }
    if body.get("created_at") is not None:
        created_at = str(body["created_at"])
        # PostgresStore indexes created_at as a UTC instant, so a supplied value
        # must be in this grammar and name an instant that has a UTC
        # representation. Absent or null means now (the dataclass default).
        try:
            if not _BENCHMARK_CREATED_AT.fullmatch(created_at):
                raise ValueError(created_at)
            dt.datetime.fromisoformat(created_at.replace("Z", "+00:00")).astimezone(dt.UTC)
        except (ValueError, OverflowError):
            raise api_error(
                400,
                "created_at must be YYYY-MM-DDTHH:MM:SS, optionally with up to six "
                "fractional digits, followed by Z or +HH:MM/-HH:MM, "
                "within years 0001-9999 in UTC",
                ErrorType.BAD_REQUEST,
            ) from None
        kwargs["created_at"] = created_at
    for field in ("id", "model", "provider", "provider_name", "status"):
        if not kwargs[field]:
            raise api_error(400, f"{field} is required", ErrorType.BAD_REQUEST)
    return ProviderBenchmarkSample(**kwargs)


def _optional_str(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value)
    return text if text else None


def _optional_int(value: Any) -> int | None:
    if value is None or value == "":
        return None
    return int(value)


def _optional_float(value: Any) -> float | None:
    if value is None or value == "":
        return None
    return float(value)


# Ceiling on rotation probes per /run invocation. Each one is a real,
# billed completion; with a 1-minute EventBridge cadence the worst case is
# ROTATION_MAX_PER_RUN real requests per minute. A typo'd or hostile Input
# JSON must not be able to turn the monitor into a spend firehose.
ROTATION_MAX_PER_RUN = 8


def _rotation_count(body: dict[str, Any]) -> int:
    try:
        count = int(body.get("rotation_count") or 0)
    except (TypeError, ValueError):
        return 0
    return max(0, min(count, ROTATION_MAX_PER_RUN))


def _rotation_models(body: dict[str, Any]) -> frozenset[str] | None:
    raw = body.get("rotation_models")
    if not isinstance(raw, list):
        return None
    models = frozenset(str(item) for item in raw if isinstance(item, str) and item)
    return models or None


def _is_true(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "on"}
