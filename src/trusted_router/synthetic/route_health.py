from __future__ import annotations

import datetime as dt
import hashlib
import json
import logging
import re
import threading
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace

from trusted_router.catalog_data import ModelEndpoint
from trusted_router.probed_routes import rotation_candidates as rotation_candidates
from trusted_router.provider_error_detail import parse_error_message
from trusted_router.provider_manifest_policy import (
    ROW_ONLY_PRICE_DEADLINES,
    SELF_RENEWING_SALE_ENDS,
)
from trusted_router.provider_reliability import (
    PROVIDER_FUNDING_ERROR_TYPE,
    PROVIDER_TIMEOUT_ERROR_TYPE,
)
from trusted_router.storage_models import (
    ProviderBenchmarkSample,
    SyntheticProbeSample,
    scrub_provider_error_message,
)
from trusted_router.store_protocol import Store
from trusted_router.unserved_route_hold_plan import (
    REQUALIFY_WINDOW,
    recently_lifted_routes,
    unserved_hold_hours,
)

logger = logging.getLogger(__name__)

_SAMPLES_PER_ROUTE_LIMIT = 48
_BATCH_SAMPLE_LIMIT = 100_000
_DEGRADATION_WINDOW_HOURS = 24
# Partial degradation (a flaky route: >=25% failures, not a full outage) is
# reported once a day as one grouped digest, not every hourly pass. Chronic
# flappers (near-ai, fortanix glm-5.3-flash at 25-30% for days) paged hourly
# with nothing to act on. Full outages (kind="availability") still page every
# pass. The digest fingerprint carries the date, so each day's digest is one
# new Sentry issue (one email) and every pass in the digest hour folds into it.
DEGRADATION_DIGEST_HOUR_UTC = 14
# A route that never works, on sale and probed too rarely for any rule above.
# Most routes are probed one to three times a day, so one can stay under six
# failures in 48 hours for weeks: atlas-cloud/z-ai/glm-5v-turbo had served
# nothing since at least November 8, 2026 and first alerted on December 19
# (Sentry QUILL-ROUTER-PV). Reported once a day, at the digest hour.
DEAD_ROUTE_WINDOW = dt.timedelta(days=7)
DEAD_ROUTE_MIN_SPAN = dt.timedelta(days=2)
DEAD_ROUTE_MAX_AGE = dt.timedelta(days=2)
_DEAD_ROUTE_KIND = "dead"
# The provider read the request and will not serve it. A refused key (401, 403),
# no funds (402), capacity (429, 5xx) and our own probe's limits (no status)
# say nothing about whether the model works.
_DEAD_ROUTE_STATUSES = frozenset({400, 404, 410, 422})
_CONFIGURATION_ERROR_TYPES = frozenset({
    "provider_auth_config", "unsupported_route", "probe_config_error",
    # The route's upstream account is out of funds or quota
    # (probes._provider_funding_error_type): a recharge or a higher quota
    # fixes it, so it pages as configuration, not availability.
    PROVIDER_FUNDING_ERROR_TYPE,
})
# A provider refusing OUR managed account (HTTP 401/403 on Credits traffic):
# a revoked key, an exhausted plan allowance or billing, or withdrawn model
# access. Configured-route probes reach one route only a few times a day, so
# the six-probe streak below alerted on Maple's exhausted allowance about 8.5
# hours after real traffic began failing (2026-11-20). Real Credits traffic
# and probes both count here; BYOK samples never do, because a 403 there is
# the customer's own key.
ACCOUNT_REFUSAL_STATUSES = frozenset({401, 403})
# provider_auth_config: probes; provider_auth_error: inline inference
# (services/inference_errors.py); provider_error: other organic writers;
# probe_config_error: a probe whose provider labels a dead key
# invalid_request_error (Inceptron, Sentry QUILL-ROUTER-PQ). Only the status
# above makes that one a refusal, and our own router's 401/403 never has it.
ACCOUNT_REFUSAL_ERROR_TYPES = frozenset({
    "provider_auth_config", "provider_auth_error", "provider_error", "probe_config_error",
})
ACCOUNT_REFUSAL_MIN_SAMPLES = 3
# A streak qualifies when it spans this long, or when every one of a route's
# newest ACCOUNT_REFUSAL_SATURATED samples is a refusal (a busy route refused
# 20 times in a row is no burst, whatever the span).
ACCOUNT_REFUSAL_MIN_SPAN = dt.timedelta(minutes=10)
ACCOUNT_REFUSAL_SATURATED = 20
ACCOUNT_REFUSAL_MAX_AGE = dt.timedelta(hours=1)
# Total rows: one full per-route window for every candidate route, bounded.
ACCOUNT_REFUSAL_READ_LIMIT_MAX = 50_000
# The fast pass reports a refused route once per hour per process; the hourly
# sweep keeps re-reporting on its own cadence while the refusal lasts.
ACCOUNT_REFUSAL_FAST_COOLDOWN = dt.timedelta(hours=1)
_FAST_REFUSAL_REPORTED: dict[tuple[str, str], dt.datetime] = {}
_FAST_REFUSAL_LOCK = threading.Lock()
# Same bound the sample write paths apply (probes._rotation_error_sample and
# the internal benchmark ingest), re-applied here so an alert never carries
# more than a stored sample could.
_ALERT_ERROR_MESSAGE_MAX_CHARS = 300
# error_type can echo a provider's own error code; admit only short
# identifier-shaped values into availability alerts.
_ALERT_ERROR_TYPE_MAX_CHARS = 64
_ALERT_ERROR_TYPE_RE = re.compile(r"[A-Za-z][A-Za-z0-9_.-]*")

# A route-health alert means "this route is structurally broken — quarantine
# it". Transient/capacity failures (rate limits, gateway/no-upstream, timeouts,
# dropped connections) are NOT actionable that way: the model may recover, and
# quarantining it would stop us ever re-probing it. They still count toward the
# public leaderboard's uptime display. Sustained outages page separately and
# must never become remediator quarantine decisions; the only automatic action
# on an outage is the bounded, self-expiring hold of evaluate_unserved_routes
# (UNAVAILABLE_MIN_SPAN of uninterrupted failure, proven per-route by a sibling
# success, lifted after 24h so the route is probed again).
# Structural failures — 4xx model-not-found / bad-request / auth (except 429) —
# do page.
_TRANSIENT_ERROR_TYPES = frozenset(
    {
        "TimeoutError",
        "ReadTimeout",
        "ConnectTimeout",
        "WriteTimeout",
        "PoolTimeout",
        "ConnectError",
        "ReadError",
        "WriteError",
        "RemoteProtocolError",
        PROVIDER_TIMEOUT_ERROR_TYPE,
    }
)
_TRANSIENT_ERROR_STATUSES = frozenset({429, 500, 502, 503, 504, 529})


def _is_transient_failure(sample: object) -> bool:
    status = getattr(sample, "error_status", None)
    if status in _TRANSIENT_ERROR_STATUSES:
        return True
    return getattr(sample, "error_type", None) in _TRANSIENT_ERROR_TYPES


@dataclass(frozen=True)
class RouteHealthFlag:
    provider: str
    model: str
    samples: int
    failures: int
    failure_rate: float
    newest_error_type: str | None
    newest_error_message: str | None
    kind: str = "structural"
    # HTTP status of the newest failure, when the probe recorded one. Sustained
    # availability alerts carry this and the error class, never provider text.
    newest_error_status: int | None = None
    # A configuration flag raised by the account-refusal rule: every sample in
    # its streak was an HTTP 401/403 refusal of TR's managed account.
    account_refusal: bool = False
    # Configured-route rule only: the streak did not yet qualify one sweep
    # ago (CONFIGURATION_REPORT_INTERVAL), so this pass is the episode's onset.
    onset: bool = True
    # Configured-route rule only: a failure arrived since the previous sweep.
    # False means the evidence is the same stale streak as last pass.
    fresh: bool = True


def evaluate_route_health(
    store: Store,
    *,
    routes: list[tuple[str, str]] | None = None,
    window_hours: int = 48,
    min_samples: int = 6,
    failure_threshold: float = 0.95,
) -> list[RouteHealthFlag]:
    """Return provider/model routes whose recent failure rate is too high."""
    now = dt.datetime.now(dt.UTC)
    cutoff = now - dt.timedelta(hours=window_hours)
    if routes is None:
        routes = [
            (provider, model)
            for provider, models in rotation_candidates().items()
            for model in models
        ]
    if not routes:
        return []

    route_set = set(routes)
    samples_by_route: dict[tuple[str, str], list[ProviderBenchmarkSample]] = {
        route: [] for route in route_set
    }
    # Only the dead-route rule reads past cutoff; every other rule drops older
    # samples itself.
    samples = store.provider_route_benchmark_samples(
        cutoff=min(cutoff, now - DEAD_ROUTE_WINDOW).isoformat().replace("+00:00", "Z"),
        per_route_limit=_SAMPLES_PER_ROUTE_LIMIT,
        limit=min(_BATCH_SAMPLE_LIMIT, len(route_set) * _SAMPLES_PER_ROUTE_LIMIT),
    )
    lifted = recently_lifted_routes(now=now)
    served = _successes_by_provider(samples)
    for sample in samples:
        route = (sample.provider, sample.model)
        if route in samples_by_route:
            samples_by_route[route].append(sample)
    refusals_by_route = _account_refusals_by_route(store, route_set, now)

    flags: list[RouteHealthFlag] = []
    for provider, model in routes:
        route_samples = samples_by_route[(provider, model)]
        refusal = None if refusals_by_route is None else _account_refusal_flag(
            provider, model,
            _unique_samples(route_samples + refusals_by_route.get((provider, model), [])),
            now, cutoff,
        )
        if refusal is not None:
            flags.append(refusal)
            continue
        configuration = _configuration_flag(
            provider, model, route_samples, now, cutoff, min_samples,
        )
        if configuration is not None:
            flags.append(configuration)
            continue
        sample_count = 0
        failure_count = 0
        newest_error: tuple[dt.datetime, str | None, str | None] | None = None
        recent: list[tuple[dt.datetime, ProviderBenchmarkSample]] = []
        probed: list[dt.datetime] = []
        for sample in samples_by_route[(provider, model)]:
            if sample.source != "synthetic":
                continue
            created_at = _parse_created_at(sample.created_at)
            if created_at is None or created_at < cutoff:
                continue
            if created_at <= now:
                # Every probe, whatever it found: only a pause in probing
                # ends an episode, not a probe the availability rule skips.
                probed.append(created_at)
            if sample.status == "unsupported":
                continue
            if sample.status not in {"error", "success"}:
                continue
            if created_at > now:
                continue
            recent.append((created_at, sample))
            # Transient/capacity failures don't page (and don't dilute the
            # denominator) — they aren't a "quarantine me" signal.
            if sample.status == "error" and _is_transient_failure(sample):
                continue

            sample_count += 1
            if sample.status == "error":
                failure_count += 1
                if newest_error is None or created_at > newest_error[0]:
                    newest_error = (
                        created_at,
                        sample.error_type,
                        sample.error_message,
                    )

        if sample_count < min_samples or failure_count / sample_count < failure_threshold:
            availability = _availability_flag(
                provider, model, recent, now, min_samples, since=_probing_since(probed),
            )
            # A just-lifted route is on trial instead (evaluate_unserved_routes).
            if availability is None and (provider, model) not in lifted:
                availability = _dead_route_flag(
                    provider, model, route_samples, served.get(provider, []), now, min_samples,
                )
            if availability is not None:
                flags.append(availability)
            continue
        failure_rate = failure_count / sample_count
        flags.append(
            RouteHealthFlag(
                provider=provider,
                model=model,
                samples=sample_count,
                failures=failure_count,
                failure_rate=failure_rate,
                newest_error_type=newest_error[1] if newest_error else None,
                newest_error_message=newest_error[2] if newest_error else None,
            )
        )
    return flags


# A listed route the provider refuses to serve. These thresholds feed the
# hourly price refresh's automatic route hold (scripts/pricing/
# unserved_route_holds.py), so they are deliberately stricter than the
# route-configuration alert above: at least six consecutive configured-route
# probes, all answered with a model-not-served class, spanning at least three
# hours, the newest within twelve. Transient classes (timeouts, 429/5xx) and
# probe_config_error break the streak, as does any success.
#
# The freshness and gap bounds are sized to the real probe cadence, not to a
# steady one. Configured-route probes are rotation picks: uniform over ~80
# providers, then uniform over that provider's models (probes.
# choose_rotation_target). One route is probed a few times a day at random
# intervals; gaps of 6-11 hours between two probes of the same route are
# routine (makora/meta-models/muse-spark-open-816b-a42b-nvfp4, 2026-11-11
# 19:00Z to 11-12 05:30Z). With a two-hour newest bound and a six-hour gap
# bound no real streak ever qualified (#2504 held nothing while two routes
# had failed every probe for over a day). Freshness is still proven: the
# sibling success must fall within UNSERVED_SIBLING_SUCCESS_WINDOW, so the
# monitors are probing this provider now and its account serves.
UNSERVED_MIN_SAMPLES = 6
UNSERVED_MIN_SPAN = dt.timedelta(hours=3)
UNSERVED_MAX_AGE = dt.timedelta(hours=12)
# provider_auth_config counts only together with the sibling rule below: a 403
# on one model while the same key serves another model is per-model access,
# not a broken credential.
_UNSERVED_ERROR_TYPES = frozenset({"unsupported_route", "provider_auth_config"})
# The provider must have served a different model since this route began
# failing, within the last six hours. Without that proof
# the failure may be ours (a broken adapter, a revoked key, a blocked egress)
# and holding routes one by one would hide a provider-wide problem.
UNSERVED_SIBLING_SUCCESS_WINDOW = dt.timedelta(hours=6)
# A held route is not probed for the whole hold (scripts/pricing/
# unserved_route_holds.HOLD_HOURS, 24h), so a gap this long separates two
# episodes. It must stay well under the hold length and well over the
# routine gap between two rotation picks of one route; a test pins both.
UNSERVED_MAX_PROBE_GAP = dt.timedelta(hours=16)
# A route whose every probe has failed, of any provider-side class (5xx, 429,
# timeouts and 4xx included), for this long is held the same way. Chutes
# answered HTTP 502 for qwen/qwen3.5-27b for over 13 hours while serving its
# other models (Sentry QUILL-ROUTER-HR): the route stayed advertised, customer
# requests tried it first, and route-availability paged every hour. Transient
# classes are excluded from the model-not-served streak above because one
# capacity blip proves nothing; six hours of nothing else is an outage.
# Router- and monitor-origin failures and probe_config_error still break the
# streak: they are our failures, not the provider's.
UNAVAILABLE_MIN_SPAN = dt.timedelta(hours=6)
# A route whose hold lifted within REQUALIFY_WINDOW is on trial. The hold
# already proved hours of nothing but failure, and the lift only guessed that
# it had ended, so fewer failures confirm that it has not. They must be every
# probe since the lift: one success ends the trial and the full rules above
# apply again, so a route that is merely flaky is not held on three bad probes.
# Sentry QUILL-ROUTER-PJ: Chutes' dealignai/glm-5.3-flash-uncensored was lifted
# 2026-12-17 10:57Z and failed its next four probes, at 20:41, 01:01, 05:01 and
# 07:39Z. One route gets only a few random probes a day, so six had not arrived
# by 17:00Z, while customer requests to it failed for 22 hours.
TRIAL_MIN_SAMPLES = 3
TRIAL_MIN_SPAN = dt.timedelta(hours=3)
# The hold rules read REQUALIFY_WINDOW, and a trial needs every probe since the
# lift. The busiest route had 230 samples in 96 hours on 2026-12-18 (19,458 in
# all), so this leaves room; a route that still reaches it gets no trial.
_HOLD_SAMPLES_PER_ROUTE_LIMIT = 480


@dataclass(frozen=True)
class UnservedRoute:
    provider: str
    model: str
    samples: int
    first_failure_at: str
    last_failure_at: str
    error_types: tuple[str, ...]
    # "unserved": a model-not-served streak; "unavailable": a sustained outage.
    kind: str = "unserved"
    # When the route's own failures first met the rule (sample count, span and
    # error count), judged oldest first. Fixed for the episode, unlike
    # last_failure_at, so the route-hold alert can tell how long a hold has
    # been due. Empty on rows built without it; readers fall back to
    # last_failure_at.
    qualified_at: str = ""
    # The lift this route is on trial for, when it meets the trial rule.
    trial_lifted_at: str = ""
    # It meets no other rule. Whoever places the hold then confirms that its
    # manifest shows the same lift (drop_unproven_trials), no alert rule may
    # have flagged it (trial_hold_flags), and the overdue clock, which is the
    # full rules', has not started.
    trial_only: bool = False
    newest_error_type: str | None = None
    newest_error_status: int | None = None


def _breaks_outage_streak(sample: ProviderBenchmarkSample) -> bool:
    from trusted_router.synthetic.components import is_router_origin_error

    error_type = sample.error_type
    if sample.status == "unsupported":
        # A model-not-served answer is a provider refusal; an outage that
        # alternates it with 5xx is still an outage of this route.
        return error_type not in _UNSERVED_ERROR_TYPES
    return (
        sample.status != "error"
        or error_type == "probe_config_error"
        or is_router_origin_error(error_type)
    )


def _qualified_at(
    run: list[tuple[dt.datetime, ProviderBenchmarkSample]],
    min_span: dt.timedelta,
    *,
    min_errors: int = 0,
) -> dt.datetime:
    """The first moment the run (newest first) met the count and span rules.

    The sibling-success proof is not part of it: that is judged now, from a
    six-hour window that slides, and would move this time with it.
    """
    chronological = list(reversed(run))
    start = chronological[0][0]
    errors = 0
    for count, (created, sample) in enumerate(chronological, start=1):
        errors += sample.status == "error"
        if count >= UNSERVED_MIN_SAMPLES and created - start >= min_span and errors >= min_errors:
            return created
    return run[0][0]


def probed_routes() -> frozenset[tuple[str, str]]:
    """trusted_router.probed_routes.probed_routes, from this module's
    rotation_candidates (which tests replace)."""
    return frozenset(
        (provider, model)
        for provider, models in rotation_candidates().items()
        for model in models
    )


def evaluate_unserved_routes(
    store: Store,
    *,
    routes: list[tuple[str, str]] | None = None,
    now: dt.datetime | None = None,
    window_hours: int = 48,
    lifted: Mapping[tuple[str, str], dt.datetime] | None = None,
) -> list[UnservedRoute]:
    """Routable routes the provider lists but has refused for hours.

    Two kinds qualify: a model-not-served streak (UNSERVED_MIN_SPAN) and a
    sustained outage of every probe (UNAVAILABLE_MIN_SPAN). Both need a fresh
    sibling success, so a provider-wide or TrustedRouter-side failure is never
    held one route at a time.

    ``lifted`` maps each route whose hold lifted recently to the lift time;
    by default it is read from the deployed manifests. Such a route is on
    trial: TRIAL_MIN_SAMPLES failures over TRIAL_MIN_SPAN hold it again when
    every probe since the lift failed. The trial reads back over the whole
    REQUALIFY_WINDOW, so a success since the lift cannot leave the read while
    the trial lasts; the full rules keep to ``window_hours``. Without every
    probe since the lift in hand there is no trial, and none when the failures
    run on from before the lift: the full rules judge that outage.

    Reads the same bounded per-route sample query as evaluate_route_health.
    Raises whatever the analytics read raises: callers must treat an error as
    "no evidence", never as "no unserved routes".
    """
    now = now or dt.datetime.now(dt.UTC)
    window_start = now - dt.timedelta(hours=window_hours)
    cutoff = min(window_start, now - REQUALIFY_WINDOW)
    if lifted is None:
        lifted = recently_lifted_routes(now=now)
    if routes is None:
        routes = [
            (provider, model)
            for provider, models in rotation_candidates().items()
            for model in models
        ]
    if not routes:
        return []
    route_set = set(routes)
    samples = store.provider_route_benchmark_samples(
        cutoff=cutoff.isoformat().replace("+00:00", "Z"),
        per_route_limit=_HOLD_SAMPLES_PER_ROUTE_LIMIT,
        limit=min(_BATCH_SAMPLE_LIMIT, len(route_set) * _HOLD_SAMPLES_PER_ROUTE_LIMIT),
    )
    by_route: dict[tuple[str, str], list[tuple[dt.datetime, ProviderBenchmarkSample]]] = {}
    # The full rules judge their own window and sample count, as before the
    # trial needed a longer read.
    recent_by_route: dict[tuple[str, str], list[tuple[dt.datetime, ProviderBenchmarkSample]]] = {}
    read_counts: dict[tuple[str, str], int] = {}
    successes: dict[str, list[tuple[dt.datetime, str]]] = {}
    sibling_cutoff = now - UNSERVED_SIBLING_SUCCESS_WINDOW
    for sample in sorted(samples, key=lambda sample: sample.created_at, reverse=True):
        read_route = (sample.provider, sample.model)
        read_counts[read_route] = read_counts.get(read_route, 0) + 1
        created = _parse_created_at(sample.created_at)
        if created is None or created < cutoff or created > now:
            continue
        if sample.status == "success":
            # A served probe proves the route (or, for a sibling, the provider
            # account) works at that moment. Every Store implementation of
            # provider_route_benchmark_samples returns synthetic probes only;
            # a non-probe success, should one ever arrive, is kept as the
            # conservative reading: it breaks this route's streak but is
            # never sibling proof, which only our own probe credential gives.
            # Only a sibling's newest samples count, as when that was the read.
            if (
                created >= sibling_cutoff and sample.source == "synthetic"
                and read_counts[read_route] <= _SAMPLES_PER_ROUTE_LIMIT
            ):
                successes.setdefault(sample.provider, []).append((created, sample.model))
        elif sample.source != "synthetic":
            continue
        route = (sample.provider, sample.model)
        if route in route_set:
            by_route.setdefault(route, []).append((created, sample))
            if created >= window_start and read_counts[read_route] <= _SAMPLES_PER_ROUTE_LIMIT:
                recent_by_route.setdefault(route, []).append((created, sample))

    unserved: list[UnservedRoute] = []
    for provider, model in sorted(route_set):
        history = sorted(by_route.get((provider, model), []), key=lambda pair: pair[0], reverse=True)
        recent = sorted(
            recent_by_route.get((provider, model), []), key=lambda pair: pair[0], reverse=True,
        )
        # Probes stop while a route is held. Failures from before a gap belong
        # to an earlier episode and must not re-arm a freshly lifted route on
        # its first new probe.
        streak = _newest_run(recent, _is_refusal_to_serve)
        outage = _newest_run(recent, _is_outage_failure)
        whole_outage = _newest_run(history, _is_outage_failure)

        def qualifies(
            run: list[tuple[dt.datetime, ProviderBenchmarkSample]],
            min_span: dt.timedelta,
            *,
            min_samples: int = UNSERVED_MIN_SAMPLES,
            _provider: str = provider,
            _model: str = model,
        ) -> bool:
            return not (
                len(run) < min_samples
                or now - run[0][0] > UNSERVED_MAX_AGE
                or run[0][0] - run[-1][0] < min_span
                # The sibling success must come after this route began failing:
                # a success from before a provider-wide break proves nothing.
                or not any(
                    sibling != _model and created >= run[-1][0]
                    for created, sibling in successes.get(_provider, [])
                )
            )

        lifted_at = lifted.get((provider, model))
        trial = (
            lifted_at is not None
            and lifted_at >= cutoff
            # The read returned every sample since the lift.
            and len(samples) < _BATCH_SAMPLE_LIMIT
            and (
                read_counts.get((provider, model), 0) < _HOLD_SAMPLES_PER_ROUTE_LIMIT
                or history[-1][0] <= lifted_at
            )
            # They are all failures, and this outage began among them.
            and not any(
                not _is_outage_failure(sample) for created, sample in history if created > lifted_at
            )
            and bool(whole_outage) and whole_outage[-1][0] > lifted_at
            and qualifies(whole_outage, TRIAL_MIN_SPAN, min_samples=TRIAL_MIN_SAMPLES)
        )

        if qualifies(streak, UNSERVED_MIN_SPAN):
            evidence, kind = streak, "unserved"
            qualified_at: dt.datetime | None = _qualified_at(streak, UNSERVED_MIN_SPAN)
        elif qualifies(outage, UNAVAILABLE_MIN_SPAN) and (
            # Refusal answers may sit inside an outage, but a streak that is
            # mostly refusals is judged by the model-not-served rule above
            # (where a transient head deliberately restarts it).
            sum(sample.status == "error" for _, sample in outage) >= UNSERVED_MIN_SAMPLES
        ):
            evidence, kind = outage, "unavailable"
            qualified_at = _qualified_at(
                outage, UNAVAILABLE_MIN_SPAN, min_errors=UNSERVED_MIN_SAMPLES,
            )
        elif trial:
            evidence, qualified_at = whole_outage, None
            kind = (
                "unserved" if all(_is_refusal_to_serve(sample) for _, sample in whole_outage)
                else "unavailable"
            )
        else:
            continue
        unserved.append(
            UnservedRoute(
                provider=provider,
                model=model,
                samples=len(evidence),
                first_failure_at=_iso_z(evidence[-1][0]),
                last_failure_at=_iso_z(evidence[0][0]),
                error_types=tuple(sorted({str(sample.error_type) for _, sample in evidence})),
                kind=kind,
                qualified_at="" if qualified_at is None else _iso_z(qualified_at),
                trial_lifted_at=_iso_z(lifted_at) if trial and lifted_at is not None else "",
                trial_only=qualified_at is None,
                newest_error_type=evidence[0][1].error_type,
                newest_error_status=evidence[0][1].error_status,
            )
        )
    return unserved


def _is_refusal_to_serve(sample: ProviderBenchmarkSample) -> bool:
    return (
        sample.status in {"unsupported", "error"}
        and sample.error_type in _UNSERVED_ERROR_TYPES
        # A passed-through 429/5xx keeps its model-ish error type; it is still
        # capacity, not a refusal to serve.
        and not _is_transient_failure(sample)
    )


def _is_outage_failure(sample: ProviderBenchmarkSample) -> bool:
    return not _breaks_outage_streak(sample)


def _newest_run(
    history: list[tuple[dt.datetime, ProviderBenchmarkSample]],
    belongs: Callable[[ProviderBenchmarkSample], bool],
) -> list[tuple[dt.datetime, ProviderBenchmarkSample]]:
    """The newest unbroken run of samples that belong, newest first."""
    run: list[tuple[dt.datetime, ProviderBenchmarkSample]] = []
    for created, sample in history:
        if not belongs(sample) or (run and run[-1][0] - created > UNSERVED_MAX_PROBE_GAP):
            break
        run.append((created, sample))
    return run


def trial_hold_flags(
    flags: Iterable[RouteHealthFlag],
    held: Mapping[tuple[str, str], UnservedRoute],
) -> list[RouteHealthFlag]:
    """A flag for each pending trial hold that nothing else will announce.

    A trial hold needs fewer failures than any alert rule, so without this the
    route would be taken off sale with nothing said. Only the kinds a hold
    supersedes announce it (split_held_flags): a configuration flag pages as
    itself and a degradation flag waits for the daily digest.
    """
    announced = {
        (flag.provider, flag.model) for flag in flags if flag.kind in _HOLD_SUPERSEDES_KINDS
    }
    return [
        RouteHealthFlag(
            provider=route.provider, model=route.model, samples=route.samples,
            failures=route.samples, failure_rate=1.0,
            newest_error_type=route.newest_error_type, newest_error_message=None,
            kind=_TRIAL_HOLD_KIND, newest_error_status=route.newest_error_status,
        )
        for key, route in sorted(held.items())
        if route.trial_lifted_at and key not in announced
    ]


def _iso_z(value: dt.datetime) -> str:
    return value.astimezone(dt.UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


# The hourly sweep's cadence. A configured-route streak qualifies for up to six
# hours after its newest failure, because one route is probed only a few times
# a day. Paging on every sweep of it re-raised the same evidence hourly: on
# 2026-11-21 Maple's 403 streak (newest sample 01:15Z) regressed the resolved
# Sentry issue at 03:01Z and 04:01Z while Maple was serving again. So the rule
# pages at onset only. A streak that keeps getting new failures is re-paged
# once a day at the digest hour; a stale one is only logged.
CONFIGURATION_REPORT_INTERVAL = dt.timedelta(hours=1)
_CONFIGURATION_MAX_AGE = dt.timedelta(hours=6)
_CONFIGURATION_MIN_SPAN = dt.timedelta(minutes=30)


def _configuration_streak_qualifies(
    streak: list[tuple[dt.datetime, ProviderBenchmarkSample]],
    at: dt.datetime,
    min_samples: int,
) -> bool:
    return (
        len(streak) >= min_samples
        and at - streak[0][0] <= _CONFIGURATION_MAX_AGE
        and streak[0][0] - streak[-1][0] >= _CONFIGURATION_MIN_SPAN
    )


def _configuration_flag(
    provider: str,
    model: str,
    samples: list[ProviderBenchmarkSample],
    now: dt.datetime,
    cutoff: dt.datetime,
    min_samples: int,
) -> RouteHealthFlag | None:
    # Exclusion from provider uptime is not exclusion from operational alerts.
    # Only current routable pairs reach this evaluator. Do not auto-quarantine:
    # auth and probe configuration must remain observable until recovery.
    from trusted_router.synthetic.components import is_router_origin_error

    recent = sorted(
        (
            (created, sample) for sample in samples
            if sample.source == "synthetic"
            and (created := _parse_created_at(sample.created_at)) is not None
            and cutoff <= created <= now
        ),
        key=lambda pair: pair[0], reverse=True,
    )
    streak: list[tuple[dt.datetime, ProviderBenchmarkSample]] = []
    for pair in recent:
        sample = pair[1]
        if sample.status in {"unsupported", "error"} and (
            sample.error_type in _CONFIGURATION_ERROR_TYPES
        ):
            streak.append(pair)
            continue
        if (
            streak
            and streak[0][1].error_type == PROVIDER_FUNDING_ERROR_TYPE
            and (
                (sample.status == "error" and _is_transient_failure(sample))
                or is_router_origin_error(sample.error_type)
            )
        ):
            # A timeout, a plain 429/5xx or a failure of our own (router- or
            # monitor-origin, stored as "unsupported") says nothing about the
            # account. Inside a streak whose newest answer is out-of-funds it
            # neither counts nor ends the streak. The availability rule
            # counts transients and drops router-origin samples, so ending
            # the streak here would page it as an outage, or (with
            # _availability_flag's funding guard) page nothing at all. Older
            # provider_error 503s that predate funding classification are
            # transients too. A success or any other failure still ends it.
            continue
        break
    if not _configuration_streak_qualifies(streak, now, min_samples):
        return None
    # The same streak as the previous sweep saw it: a success breaks a streak
    # wherever it falls, so the streak then is this one's older part.
    previous = now - CONFIGURATION_REPORT_INTERVAL
    earlier = [pair for pair in streak if pair[0] <= previous]
    return RouteHealthFlag(
        provider=provider, model=model, samples=len(streak), failures=len(streak),
        failure_rate=1.0, newest_error_type=streak[0][1].error_type,
        newest_error_message=_alert_error_message(streak[0][1].error_message),
        kind="configuration",
        onset=not _configuration_streak_qualifies(earlier, previous, min_samples),
        fresh=streak[0][0] > previous,
    )


def evaluate_account_refusals(
    store: Store,
    *,
    routes: list[tuple[str, str]] | None = None,
    now: dt.datetime | None = None,
) -> list[RouteHealthFlag]:
    """The account-refusal rule alone, from its own small read.

    The synthetic worker runs this on every pass between the hourly full
    sweeps, so a provider refusing TR's account alerts within minutes. Only
    organic evidence is read here; the hourly sweep adds the probes.
    """
    now = now or dt.datetime.now(dt.UTC)
    if routes is None:
        routes = [
            (provider, model)
            for provider, models in rotation_candidates().items()
            for model in models
        ]
    route_set = set(routes)
    by_route = _account_refusals_by_route(store, route_set, now, strict=True)
    assert by_route is not None  # strict re-raises instead
    cutoff = now - ACCOUNT_REFUSAL_MAX_AGE - ACCOUNT_REFUSAL_MIN_SPAN
    flags = []
    for provider, model in sorted(by_route):
        flag = _account_refusal_flag(provider, model, by_route[(provider, model)], now, cutoff)
        if flag is not None:
            flags.append(flag)
    return flags


def unreported_account_refusals(
    flags: list[RouteHealthFlag], *, now: dt.datetime | None = None,
) -> list[RouteHealthFlag]:
    """The fast pass's flags not already reported within the cooldown.

    Without this every pass (about every three minutes) re-emitted the same
    refusal. A route that recovers and is refused again after the cooldown
    alerts again.
    """
    now = now or dt.datetime.now(dt.UTC)
    fresh = []
    with _FAST_REFUSAL_LOCK:
        for flag in flags:
            route = (flag.provider, flag.model)
            last = _FAST_REFUSAL_REPORTED.get(route)
            if last is not None and now - last < ACCOUNT_REFUSAL_FAST_COOLDOWN:
                continue
            _FAST_REFUSAL_REPORTED[route] = now
            fresh.append(flag)
    return fresh


def _account_refusals_by_route(
    store: Store, routes: set[tuple[str, str]], now: dt.datetime, *, strict: bool = False,
) -> dict[tuple[str, str], list[ProviderBenchmarkSample]] | None:
    """Newest Credits samples (organic and probe) of each recently refused route.

    In the hourly sweep a failed read only loses the fast path; the synthetic
    configured-route rule still alerts on its own evidence. The every-pass
    scope has no other evidence, so there (strict) the error propagates and
    the endpoint reports the pass as not evaluated.
    """
    cutoff = now - ACCOUNT_REFUSAL_MAX_AGE - ACCOUNT_REFUSAL_MIN_SPAN
    try:
        samples = store.provider_account_refusal_samples(
            cutoff=cutoff.isoformat().replace("+00:00", "Z"),
            per_route_limit=ACCOUNT_REFUSAL_SATURATED,
            limit=min(ACCOUNT_REFUSAL_READ_LIMIT_MAX,
                      ACCOUNT_REFUSAL_SATURATED * max(1, len(routes))),
        )
    except Exception:
        if strict:
            raise
        logger.warning("route_health.account_refusal_read_failed", exc_info=True)
        # None, not {}: without this read the rule has no recovery evidence,
        # so the sweep skips it rather than judge refusals from probes alone.
        return None
    by_route: dict[tuple[str, str], list[ProviderBenchmarkSample]] = {}
    for sample in samples:
        route = (sample.provider, sample.model)
        if route in routes:
            by_route.setdefault(route, []).append(sample)
    return by_route


def _unique_samples(samples: list[ProviderBenchmarkSample]) -> list[ProviderBenchmarkSample]:
    # The refusal read and the synthetic window both carry probe samples.
    seen: set[str] = set()
    unique = []
    for sample in samples:
        if sample.id not in seen:
            seen.add(sample.id)
            unique.append(sample)
    return unique


def _account_refusal_flag(
    provider: str,
    model: str,
    samples: list[ProviderBenchmarkSample],
    now: dt.datetime,
    cutoff: dt.datetime,
) -> RouteHealthFlag | None:
    """A fresh streak of 401/403 responses on TR-managed requests, not a diagnosis."""
    # The rule's own window, whatever the caller's: the organic read covers
    # only this long, so older probe evidence must not bridge an organic
    # recovery the read never returned.
    cutoff = max(cutoff, now - ACCOUNT_REFUSAL_MAX_AGE - ACCOUNT_REFUSAL_MIN_SPAN)
    recent = sorted(
        (
            (created, sample) for sample in samples
            if sample.usage_type == "Credits"
            and (created := _parse_created_at(sample.created_at)) is not None
            and cutoff <= created <= now
        ),
        key=lambda pair: pair[0], reverse=True,
    )
    streak = []
    for pair in recent:
        sample = pair[1]
        if (
            sample.status not in {"unsupported", "error"}
            or sample.error_status not in ACCOUNT_REFUSAL_STATUSES
            or sample.error_type not in ACCOUNT_REFUSAL_ERROR_TYPES
        ):
            break
        streak.append(pair)
    if (
        len(streak) < ACCOUNT_REFUSAL_MIN_SAMPLES
        or now - streak[0][0] > ACCOUNT_REFUSAL_MAX_AGE
        or (
            streak[0][0] - streak[-1][0] < ACCOUNT_REFUSAL_MIN_SPAN
            and len(streak) < ACCOUNT_REFUSAL_SATURATED
        )
    ):
        return None
    return RouteHealthFlag(
        provider=provider, model=model, samples=len(streak), failures=len(streak),
        failure_rate=1.0, newest_error_type=streak[0][1].error_type,
        newest_error_status=streak[0][1].error_status,
        newest_error_message=_alert_error_message(streak[0][1].error_message),
        kind="configuration", account_refusal=True,
    )


def _alert_error_message(message: str | None) -> str | None:
    # Configuration failures are probe/auth/route rejections, and the reason is
    # only in the provider's message (Sentry QUILL-ROUTER-FF carried just
    # probe_config_error). Stored messages are already scrubbed and bounded at
    # write time; scrub and bound again with the same helper so the alert can
    # never carry key-shaped material regardless of which writer stored it.
    if not message:
        return None
    return scrub_provider_error_message(message)[:_ALERT_ERROR_MESSAGE_MAX_CHARS] or None


def _error_detail_context(message: str | None) -> tuple[dict[str, str], dict[str, str]]:
    # Sentry QUILL-ROUTER-J1 (a 400 "That request was rejected") could not name
    # the rejected field: only the provider's words survived. Probes now store
    # the provider's own type/code/param and the request ID as a bounded,
    # identifier-only prefix on the message; surface them as tags (searchable)
    # and the request IDs as extra (per-event). Never in the fingerprint, so
    # grouping stays per route.
    detail, _ = parse_error_message(message)
    tags = {
        f"upstream_error_{name}": value
        for name, value in (
            ("type", detail.type), ("code", detail.code), ("param", detail.param),
        )
        if value
    }
    extra = {
        name: value
        for name, value in (
            ("upstream_request_id", detail.request_id),
            ("provider_request_id", detail.provider_request_id),
        )
        if value
    }
    return tags, extra


def _probing_since(probed: Iterable[dt.datetime]) -> dt.datetime | None:
    """The start of the newest run of probes with no gap over
    UNSERVED_MAX_PROBE_GAP, or None without probes."""
    since: dt.datetime | None = None
    for created in sorted(probed, reverse=True):
        if since is not None and since - created > UNSERVED_MAX_PROBE_GAP:
            break
        since = created
    return since


def _availability_flag(
    provider: str,
    model: str,
    recent: list[tuple[dt.datetime, ProviderBenchmarkSample]],
    now: dt.datetime,
    min_samples: int,
    *,
    since: dt.datetime | None,
) -> RouteHealthFlag | None:
    recent.sort(key=lambda pair: pair[0], reverse=True)
    failing: list[tuple[dt.datetime, ProviderBenchmarkSample]] = []
    for pair in recent:
        if pair[1].status == "success":
            break
        failing.append(pair)
    # Probes stop while a route is held, so failures from before the pause are
    # the last episode's, as in evaluate_unserved_routes: joining them paged
    # "6 consecutive probes" on the first probe after a lift, then went quiet
    # when they left the 48-hour window although the route was still down
    # (Sentry QUILL-ROUTER-PJ).
    streak = [pair for pair in failing if since is None or pair[0] >= since]
    if (
        len(streak) >= min_samples
        and now - streak[0][0] <= dt.timedelta(hours=6)
        and streak[0][0] - streak[-1][0] >= dt.timedelta(minutes=30)
    ):
        if streak[0][1].error_type == PROVIDER_FUNDING_ERROR_TYPE and all(
            pair[1].error_type == PROVIDER_FUNDING_ERROR_TYPE or _is_transient_failure(pair[1])
            for pair in failing
        ):
            # The newest answer is the provider's out-of-funds answer, every
            # other failure is one too or a transient (which says nothing
            # about the account), and the configured-route rule above has too
            # few of them to page yet; it pages once it has enough. A
            # recharge, not an outage: do not page availability. A newest
            # failure that is not funding, or any other kind of failure in
            # the streak (an empty stream, an HTTP 520), still pages: the
            # route may be down as well as out of funds. Router-origin
            # samples never reach this streak (evaluate_route_health keeps
            # only "error" and "success").
            return None
        measured, errors, kind = streak, streak, "availability"
    else:
        # Hourly route probes cannot meet the sample floor in a two-hour window.
        # Reuse the bounded query; freshness and recovery checks still apply.
        measured = [
            pair for pair in recent
            if now - pair[0] <= dt.timedelta(hours=_DEGRADATION_WINDOW_HOURS)
        ]
        errors = [pair for pair in measured if pair[1].status == "error"]
        if (
            len(measured) < max(12, min_samples)
            or len(errors) < 4
            or len(errors) / len(measured) < 0.25
            or now - measured[0][0] > dt.timedelta(minutes=30)
            or measured[0][0] - measured[-1][0] < dt.timedelta(minutes=30)
            or all(pair[1].status == "success" for pair in measured[:6])
        ):
            return None
        kind = "degradation"
    newest = errors[0][1]
    return RouteHealthFlag(
        provider=provider, model=model, samples=len(measured), failures=len(errors),
        failure_rate=len(errors) / len(measured), newest_error_type=newest.error_type,
        newest_error_message=None, kind=kind,
        newest_error_status=getattr(newest, "error_status", None),
    )


def _successes_by_provider(
    samples: Iterable[ProviderBenchmarkSample],
) -> dict[str, list[dt.datetime]]:
    """When each provider served one of our probes, whatever the model."""
    served: dict[str, list[dt.datetime]] = {}
    for sample in samples:
        if sample.source == "synthetic" and sample.status == "success":
            created = _parse_created_at(sample.created_at)
            if created is not None:
                served.setdefault(sample.provider, []).append(created)
    return served


def _dead_route_flag(
    provider: str,
    model: str,
    samples: list[ProviderBenchmarkSample],
    provider_served: list[dt.datetime],
    now: dt.datetime,
    min_samples: int,
) -> RouteHealthFlag | None:
    """A route that served no probe in hand and keeps refusing them."""
    from trusted_router.synthetic.components import is_router_origin_error

    refusals: list[tuple[dt.datetime, ProviderBenchmarkSample]] = []
    for sample in samples:
        created = _parse_created_at(sample.created_at)
        if sample.source != "synthetic" or created is None or not now - DEAD_ROUTE_WINDOW <= created <= now:
            continue
        if sample.status == "success":
            return None
        if (
            sample.error_status in _DEAD_ROUTE_STATUSES
            and not is_router_origin_error(sample.error_type)
            and sample.error_type != PROVIDER_FUNDING_ERROR_TYPE
        ):
            refusals.append((created, sample))
    refusals.sort(key=lambda pair: pair[0], reverse=True)
    if (
        len(refusals) < min_samples
        or now - refusals[0][0] > DEAD_ROUTE_MAX_AGE
        or refusals[0][0] - refusals[-1][0] < DEAD_ROUTE_MIN_SPAN
    ):
        return None
    newest_at, newest = refusals[0]
    # The provider must have been serving when it last refused this model.
    # Otherwise the refusals may all belong to an outage of the whole provider.
    if not any(
        newest_at - UNSERVED_SIBLING_SUCCESS_WINDOW <= at <= newest_at for at in provider_served
    ):
        return None
    return RouteHealthFlag(
        provider=provider, model=model, samples=len(refusals), failures=len(refusals),
        failure_rate=1.0, newest_error_type=newest.error_type,
        newest_error_message=_alert_error_message(newest.error_message),
        kind=_DEAD_ROUTE_KIND, newest_error_status=newest.error_status,
    )


def _report_dead_route(flag: RouteHealthFlag, now: dt.datetime) -> None:
    latest = _alert_error_message(flag.newest_error_message)
    summary = (
        f"route-dead: {flag.provider}/{flag.model} refused {flag.failures} probes over at least "
        f"{DEAD_ROUTE_MIN_SPAN.days} days, with no success, while {flag.provider} serves other "
        f"models{_availability_cause(flag)}. Send it one plain request: if that is refused too, "
        "hold it (provider_contracts.OPERATOR_HELD_PROVIDER_MODELS); if not, our probe sends a "
        "setting it does not accept"
    )
    if now.astimezone(dt.UTC).hour != DEGRADATION_DIGEST_HOUR_UTC:
        logger.warning("%s; reported daily", summary)
        return
    from trusted_router.synthetic.alerts import ops_alert

    detail_tags, detail_extra = _error_detail_context(latest)
    ops_alert(
        summary + (f"; latest: {latest}" if latest else ""),
        fingerprint=["route-dead", flag.provider, flag.model],
        tags={"route_provider": flag.provider, "route_model": flag.model, **detail_tags},
        extra=detail_extra or None,
    )


def _availability_cause(flag: RouteHealthFlag) -> str:
    # Sentry QUILL-ROUTER-GC paged for hours with no cause: the availability
    # alert dropped the error class the flag already held, so a 402, a 5xx and
    # a failed attestation all read the same. Carry only our own vocabulary:
    # an identifier-shaped error class and an HTTP status, never provider text.
    parts = []
    error_type = flag.newest_error_type
    if (
        isinstance(error_type, str)
        and 0 < len(error_type) <= _ALERT_ERROR_TYPE_MAX_CHARS
        and _ALERT_ERROR_TYPE_RE.fullmatch(error_type)
    ):
        parts.append(error_type)
    status = flag.newest_error_status
    if type(status) is int and 100 <= status <= 599:
        parts.append(f"HTTP {status}")
    return f" (latest: {', '.join(parts)})" if parts else ""


def _degradation_detail(flag: RouteHealthFlag) -> str:
    return (
        f"failed {flag.failures}/{flag.samples} probes ({flag.failure_rate:.0%}) "
        f"over at least 30 minutes within the last {_DEGRADATION_WINDOW_HOURS} hours"
    )


def report_degradation_digest(
    flags: list[RouteHealthFlag], *, now: dt.datetime | None = None,
) -> bool:
    """Log degraded routes every pass; page them as one daily digest.

    Returns True when this pass sent the digest to Sentry.
    """
    degraded = sorted(
        (flag for flag in flags if flag.kind == "degradation"),
        key=lambda flag: (flag.provider, flag.model),
    )
    if not degraded:
        return False
    for flag in degraded:
        logger.warning(
            "route-degradation: %s/%s %s%s",
            flag.provider, flag.model, _degradation_detail(flag), _availability_cause(flag),
        )
    now = now or dt.datetime.now(dt.UTC)
    if now.astimezone(dt.UTC).hour != DEGRADATION_DIGEST_HOUR_UTC:
        return False
    from trusted_router.synthetic.alerts import ops_alert

    day = now.astimezone(dt.UTC).date().isoformat()
    lines = "; ".join(
        f"{flag.provider}/{flag.model} {flag.failures}/{flag.samples} "
        f"({flag.failure_rate:.0%}){_availability_cause(flag)}"
        for flag in degraded
    )
    ops_alert(
        f"route-degradation daily digest {day}: {len(degraded)} flaky route"
        f"{'' if len(degraded) == 1 else 's'} failed at least 25% of probes within the last "
        f"{_DEGRADATION_WINDOW_HOURS} hours: {lines}",
        fingerprint=["route-degradation-digest", day],
        # A peer that sees a different set of flaky routes sends its own digest.
        claim_detail=hashlib.sha256(
            "\n".join(f"{flag.provider}/{flag.model}" for flag in degraded).encode()
        ).hexdigest()[:16],
        tags={"degraded_routes": str(len(degraded))},
    )
    return True


def report_route_health(
    flags: list[RouteHealthFlag], *, now: dt.datetime | None = None,
) -> None:
    """Emit one grouped Sentry message for each unhealthy route.

    Partial degradation goes to the daily digest instead (report_degradation_digest).
    """
    if not flags:
        return
    report_degradation_digest(flags, now=now)
    try:
        import sentry_sdk
    except ImportError:
        return

    for flag in flags:
        if flag.kind == _DEAD_ROUTE_KIND:
            _report_dead_route(flag, now or dt.datetime.now(dt.UTC))
            continue
        if flag.kind == "configuration":
            from trusted_router.synthetic.alerts import ops_alert

            latest = _alert_error_message(flag.newest_error_message)
            if flag.account_refusal:
                # A provider can also return 403 for a single request's policy.
                # Keep paging; status alone does not diagnose a broken account.
                newest = f"; latest HTTP {flag.newest_error_status}" if flag.newest_error_status else ""
                summary = (
                    f"route-configuration: {flag.provider} rejected TR-managed requests for "
                    f"{flag.model} ({flag.failures} consecutive HTTP 401/403 responses{newest}): "
                    "check the upstream error code for key, billing or model access errors "
                    "versus a request-specific policy rejection"
                )
            else:
                if flag.newest_error_type == PROVIDER_FUNDING_ERROR_TYPE:
                    # The provider answered TR's own account with an HTTP 402
                    # or funding wording on another 4xx (probes.
                    # _provider_funding_error_type). That wording includes
                    # quota phrases ("exceeded your current quota") some
                    # providers also use for plan limits, so the alert names
                    # both causes. The provider's words never reach it.
                    latest = None
                    summary = (
                        f"route-configuration: TR's account at {flag.provider} is out of "
                        f"funds or quota; recharge it or raise its quota ({flag.model}: "
                        f"{flag.failures} configured-route probes over at least 30 minutes got "
                        "the provider's out-of-funds or quota answer and none succeeded, "
                        f"{PROVIDER_FUNDING_ERROR_TYPE})"
                    )
                else:
                    summary = (
                        f"route-configuration: {flag.provider}/{flag.model} failed "
                        f"{flag.failures} consecutive configured-route probes over at least "
                        f"30 minutes ({flag.newest_error_type})"
                    )
                reminder = (
                    flag.fresh
                    and (now or dt.datetime.now(dt.UTC)).astimezone(dt.UTC).hour
                    == DEGRADATION_DIGEST_HOUR_UTC
                )
                if not flag.onset and not reminder:
                    # Already paged at onset (CONFIGURATION_REPORT_INTERVAL).
                    logger.warning(
                        "%s; ongoing, paged at onset%s", summary,
                        "" if flag.fresh else "; no new failure since the last sweep",
                    )
                    continue
            detail_tags, detail_extra = _error_detail_context(latest)
            ops_alert(
                summary + "; excluded from provider uptime, not operations"
                + (f"; latest: {latest}" if latest else ""),
                fingerprint=["route-configuration", flag.provider, flag.model],
                tags={"route_provider": flag.provider, "route_model": flag.model, **detail_tags},
                extra=detail_extra or None,
            )
            continue
        if flag.kind == "degradation":
            continue  # reported by report_degradation_digest above
        if flag.kind == "availability":
            from trusted_router.synthetic.alerts import ops_alert

            detail = f"failed {flag.failures} consecutive probes over at least 30 minutes"
            ops_alert(
                f"route-{flag.kind}: {flag.provider}/{flag.model} {detail}"
                + _availability_cause(flag),
                fingerprint=["route-availability", flag.provider, flag.model],
                tags={"route_provider": flag.provider, "route_model": flag.model},
            )
            continue
        latest_message = _alert_error_message(flag.newest_error_message)
        latest = (
            " ".join(part for part in (flag.newest_error_type, latest_message) if part)
            or "unknown error"
        )
        detail_tags, detail_extra = _error_detail_context(latest_message)
        message = (
            f"route-health: {flag.provider}/{flag.model} {flag.failure_rate:.0%} failure "
            f"over {flag.samples} samples (latest: {latest})"
        )
        from trusted_router.synthetic.alerts import alert_claimed

        fingerprint = ["route-health", flag.provider, flag.model]
        if not alert_claimed(fingerprint):
            continue
        with sentry_sdk.push_scope() as scope:
            scope.fingerprint = fingerprint
            scope.set_tag("route_provider", flag.provider)
            scope.set_tag("route_model", flag.model)
            scope.set_tag("failure_rate", f"{flag.failure_rate:.4f}")
            for key, value in detail_tags.items():
                scope.set_tag(key, value)
            for key, value in detail_extra.items():
                scope.set_extra(key, value)
            sentry_sdk.capture_message(message, level="error")


# Flag kinds a hold supersedes. Configuration flags keep their own alert (auth
# and probe setup stay observable) and degradation goes to the daily digest.
# A trial hold that no alert rule flagged (trial_hold_flags) is announced, but
# has no overdue clock: no alert rule dated it.
_TRIAL_HOLD_KIND = "trial-hold"
_HOLD_SUPERSEDES_KINDS = frozenset({"availability", "structural", _TRIAL_HOLD_KIND, _DEAD_ROUTE_KIND})

# How long a route may stay routable in production after it qualified for the
# unserved-route hold before the route-hold alert says the hold has not
# applied. The monitor reads the DEPLOYED manifests: a hold the price refresh
# commits reaches it only when a rollout carries that snapshot. The bound is
# two refresh cycles to commit the hold (scheduled runs start every one to two
# hours), plus scripts/deploy/price_snapshot_deploy.SNAPSHOT_MAX_WAIT_SECONDS
# (4h) for a rollout to carry the snapshot, plus the rollout itself. Shorter
# would page on every hold that is merely waiting for its deploy (Sentry
# QUILL-ROUTER-HV re-fired hourly for two hours after its hold was committed);
# it must stay well under the 24h hold. A test pins both sides. A protective
# snapshot (one that holds a route) usually skips the 4h wait, but the bound
# keeps it: a hold still waits the full 4h when main's head already had its
# one automatic deploy or the check cannot classify the snapshot.
ROUTE_HOLD_APPLY_DEADLINE = dt.timedelta(hours=8)


def split_held_flags(
    flags: list[RouteHealthFlag],
    held: Iterable[tuple[str, str]],
    applied: Iterable[tuple[str, str]] = (),
) -> tuple[list[RouteHealthFlag], list[RouteHealthFlag]]:
    """Split flags into (still paging, superseded by a pending hold).

    ``held`` are the routes the next price refresh will hold. ``applied`` are
    the routes the deployed manifests already hold: their superseded flags
    are dropped, since the hold is live and is the action.
    """
    held_routes = frozenset(held)
    applied_routes = frozenset(applied)
    paging: list[RouteHealthFlag] = []
    holding: list[RouteHealthFlag] = []
    for flag in flags:
        route = (flag.provider, flag.model)
        if flag.kind in _HOLD_SUPERSEDES_KINDS and route in applied_routes:
            continue
        if flag.kind in _HOLD_SUPERSEDES_KINDS and route in held_routes:
            holding.append(flag)
        else:
            paging.append(flag)
    return paging, holding


def route_hold_overdue_stage(route: UnservedRoute, now: dt.datetime) -> int:
    """0 while the hold may still be on its way; n once it has been due for
    n deadlines (ROUTE_HOLD_APPLY_DEADLINE) without reaching production."""
    qualified = _parse_created_at(route.qualified_at) or _parse_created_at(route.last_failure_at)
    if qualified is None:
        return 0
    return max(0, int((now - qualified) / ROUTE_HOLD_APPLY_DEADLINE))


def report_route_holds(
    flags: list[RouteHealthFlag],
    evidence: dict[tuple[str, str], UnservedRoute] | None = None,
    hold_counts: dict[tuple[str, str], int] | None = None,
    *,
    now: dt.datetime | None = None,
) -> None:
    """One alert per route and hold episode, not one per hour.

    Replaces the hourly route-availability / route-health page for a route
    already proven down long enough to hold: the hold, not another page, is
    the action. The route stays routable in production, and keeps arriving
    here, until a rollout carries the price snapshot that holds it, which can
    take hours. So the claim carries the episode (the evidence's
    first_failure_at), not the hour: one announcement per episode, then one
    route-hold-not-applied alert per ROUTE_HOLD_APPLY_DEADLINE while the hold
    is overdue. Once the hold deploys the route leaves rotation and stops
    arriving. When the hold lifts and the route still fails, the new streak
    is a new episode and announces again.

    ``hold_counts`` gives the hold count the pending hold would carry
    (unserved_route_hold_plan.next_unserved_hold_count). A repeat hold (count
    above 1: the route qualified again soon after its last hold lifted) is
    held longer and raises route-hold-repeat instead of route-hold, once per
    episode, asking a human to consider a permanent operator hold.

    A flag without evidence (none is expected) keeps the hourly claim.
    """
    from trusted_router.synthetic.alerts import ops_alert

    now = now or dt.datetime.now(dt.UTC)
    for flag in flags:
        route = (evidence or {}).get((flag.provider, flag.model))
        if route is not None and route.newest_error_type is not None:
            # The flag may rest on an earlier outage than the hold does.
            flag = replace(
                flag, newest_error_type=route.newest_error_type,
                newest_error_status=route.newest_error_status,
            )
        tags = {"route_provider": flag.provider, "route_model": flag.model}
        stage = (
            0 if route is None or route.trial_only or flag.kind == _TRIAL_HOLD_KIND
            else route_hold_overdue_stage(route, now)
        )
        claim_detail = (
            f"hour={now.astimezone(dt.UTC):%Y-%m-%dT%H}" if route is None
            else f"episode={route.first_failure_at};stage={stage}"
        )
        count = (hold_counts or {}).get((flag.provider, flag.model), 1)
        hold_hours = unserved_hold_hours(count)
        repeat = route is not None and count > 1
        if repeat:
            window_hours = int(REQUALIFY_WINDOW.total_seconds() // 3600)
            ops_alert(
                f"route-hold-repeat: {flag.provider}/{flag.model} qualified for the "
                f"provider-route-unserved hold again within {window_hours}h of its last hold "
                f"lifting{_availability_cause(flag)}; this is hold {count}, so the price refresh "
                f"holds it for {hold_hours}h instead of {unserved_hold_hours(count - 1)}h. "
                "A timed hold keeps re-admitting a route that does not recover: consider a "
                "permanent operator hold (_OPERATOR_HOLD_REASONS in the provider's "
                "scripts/pricing/providers module) until the provider confirms a fix",
                fingerprint=["route-hold-repeat", flag.provider, flag.model],
                tags={**tags, "hold_count": str(count)},
                # Once per episode, whatever the overdue stage. A trial is one
                # episode from its lift: nothing has succeeded since.
                claim_detail=(
                    None if route is None
                    else f"lift={route.trial_lifted_at}" if route.trial_lifted_at
                    else f"episode={route.first_failure_at}"
                ),
            )
        if route is not None and stage > 0:
            deadline_hours = int(ROUTE_HOLD_APPLY_DEADLINE.total_seconds() // 3600)
            ops_alert(
                f"route-hold-not-applied: {flag.provider}/{flag.model} qualified for the "
                f"provider-route-unserved hold at {route.qualified_at or route.last_failure_at}, "
                f"over {deadline_hours * stage}h ago, and is still routable in production"
                f"{_availability_cause(flag)}; a hold should reach production within "
                f"{deadline_hours}h. Check the price refresh's unserved-route step and whether "
                "a rollout has carried its snapshot (scripts/deploy/price_snapshot_deploy.py)",
                fingerprint=["route-hold-not-applied", flag.provider, flag.model],
                tags=tags,
                claim_detail=claim_detail,
            )
            continue
        if repeat:
            continue
        ops_alert(
            f"route-hold: {flag.provider}/{flag.model} has failed every probe for hours "
            f"while {flag.provider} serves other models{_availability_cause(flag)}; the hourly "
            "price refresh holds it from routing and the catalog "
            f"(provider-route-unserved) for {hold_hours}h, then re-probes it",
            # The same Sentry issue as the route-availability page that led
            # here: one outage, one issue. The hold is its next step, not a
            # second fault to triage and close.
            fingerprint=["route-availability", flag.provider, flag.model],
            tags=tags,
            claim_fingerprint=["route-hold", flag.provider, flag.model],
            claim_detail=claim_detail,
        )


ROUTE_HEALTH_UNEVALUABLE_FINGERPRINT = ["route-health-unevaluable", "analytics_unavailable"]


def report_route_health_unevaluable(exc: BaseException) -> None:
    """One grouped alert: route health could not be evaluated at all.

    Distinct from every per-route fingerprint on purpose. While operational
    analytics is unreachable no route was judged, so silence from the
    per-route alerts means "blind", never "healthy"; this issue is what says
    so, and it folds every pass on every monitor into one Sentry issue.
    """
    from trusted_router.synthetic.alerts import ops_alert

    ops_alert(
        "route-health: cannot evaluate route health; operational analytics "
        f"(ClickHouse) is unavailable ({type(exc).__name__}); no routes were evaluated",
        fingerprint=list(ROUTE_HEALTH_UNEVALUABLE_FINGERPRINT),
        tags={"error_class": type(exc).__name__},
    )


CATALOG_FRESHNESS_WARNING_HOURS = 48
# Row-only offers (ROW_ONLY_PRICE_DEADLINES) carry our own rolling freshness
# ceiling: each published price refresh sets it to the most recent 12-hour boundary
# plus a day, so it is always 12-24 hours away and the 48-hour window would
# flag it permanently. Fewer than six hours left means no refresh has renewed
# it for at least six hours past a boundary, which is worth a page.
ROLLING_ROW_DEADLINE_WARNING_HOURS = 6
# A list that no refresh has renewed for this long is stuck. A healthy one is
# hours old at most: refreshed every hour, then up to four hours until its
# rollout starts and about three until every region runs it.
PRICE_LIST_STUCK_HOURS = 24
# A listed Google retirement is reported this long before its date, and this long after.
LISTED_RETIREMENT_WARNING_DAYS = 60
LISTED_RETIREMENT_PAST_DAYS = 14
LISTED_RETIREMENT_PAGE_STALE_DAYS = 3
# When a sale ends (SELF_RENEWING_SALE_ENDS), the refresh and its rollout bring
# the next price within about seven hours. Later than this, they did not.
SALE_END_GRACE_HOURS = 12


def _sale_ends_by_itself(provider: str, deadline: dt.datetime, now: dt.datetime) -> bool:
    """Whether nobody has to do anything about this deadline: a sale's end that
    a working refresh replaces with the next price."""
    from trusted_router.catalog_ingest import provider_manifest_refreshed_at

    if deadline != SELF_RENEWING_SALE_ENDS.get(provider) or deadline <= now - dt.timedelta(hours=SALE_END_GRACE_HOURS):
        return False
    renewed = provider_manifest_refreshed_at(provider)
    return renewed is not None and dt.timedelta(0) <= now - renewed <= dt.timedelta(hours=PRICE_LIST_STUCK_HOURS)


def _price_lists_on_sale() -> dict[str, dt.datetime]:
    """When a refresh last renewed each price list that has a route on sale."""
    from trusted_router import refreshed_data
    from trusted_router.catalog import MODEL_ENDPOINTS
    from trusted_router.catalog_ingest import price_list_time, provider_manifest_refreshed_at

    lists = {}
    for provider in {endpoint.provider for endpoint in MODEL_ENDPOINTS.values()}:
        if (renewed := provider_manifest_refreshed_at(provider)) is not None:
            lists[provider] = renewed
    for kind in ("speech", "transcription"):
        try:
            raw = json.loads((refreshed_data.DIRECTORY / f"{kind}_pricing.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        checked = raw.get("source_checked_at") if isinstance(raw, dict) else None
        for source, value in checked.items() if isinstance(checked, dict) else ():
            if (renewed := price_list_time(value)) is not None:
                lists[f"{source} {kind}"] = renewed
    return lists


def report_stuck_price_lists(
    *, lists: Mapping[str, dt.datetime] | None = None, now: dt.datetime | None = None,
) -> list[str]:
    """Name, once a day, every price list on sale that no refresh renews.

    A refresh that cannot read one provider's prices keeps the old ones and
    still succeeds. Without this, the first word of it was the expiry warning
    twelve days later, and none came for a provider without an expiry.
    """
    now = now or dt.datetime.now(dt.UTC)
    if now.astimezone(dt.UTC).hour != DEGRADATION_DIGEST_HOUR_UTC:
        return []
    from trusted_router.synthetic.alerts import ops_alert

    ages = {name: now - renewed for name, renewed in (_price_lists_on_sale() if lists is None else lists).items()}
    stuck = sorted(
        (name for name, age in ages.items() if age > dt.timedelta(hours=PRICE_LIST_STUCK_HOURS)),
        key=lambda name: (-ages[name], name),
    )
    if stuck:
        day = now.astimezone(dt.UTC).date().isoformat()
        named = ", ".join(f"{name} ({ages[name] / dt.timedelta(days=1):.1f} days)" for name in stuck)
        ops_alert(
            f"price-lists-stuck {day}: {len(stuck)} of {len(ages)} price lists on sale still have old prices, "
            f"because no refresh has renewed them for over {PRICE_LIST_STUCK_HOURS} hours: {named}. The GitHub "
            "issue '[bot] Provider prices held for review' says why for most of them; for the others, the log "
            "of the hourly price refresh does. If most lists are named, it is the running release that is old.",
            fingerprint=["price-lists-stuck", day],
            tags={"stuck_price_lists": str(len(stuck))},
        )
    return stuck


def report_catalog_freshness(
    *, endpoints: Iterable[ModelEndpoint] | None = None, now: dt.datetime | None = None,
) -> list[str]:
    """Alert before runtime expiry hides a provider, without reading request data.

    The end of a sale that the refresh handles by itself is reported only when
    the routes are still off sale hours later (_sale_ends_by_itself).

    The provider-wide message is reserved for the case where every one of the
    provider's routes expires. Routes without a deadline never expire, so they
    count as serving: a provider whose only deadlines are a few promotional
    rows gets the per-model message instead.
    """
    from trusted_router.catalog import MODEL_ENDPOINTS
    from trusted_router.synthetic.alerts import ops_alert

    now = now or dt.datetime.now(dt.UTC)
    soon = now + dt.timedelta(hours=CATALOG_FRESHNESS_WARNING_HOURS)
    rolling_soon = now + dt.timedelta(hours=ROLLING_ROW_DEADLINE_WARNING_HOURS)
    by_provider: dict[str, list[tuple[dt.datetime | None, ModelEndpoint]]] = {}
    for endpoint in MODEL_ENDPOINTS.values() if endpoints is None else endpoints:
        by_provider.setdefault(endpoint.provider, []).append((endpoint.catalog_valid_until, endpoint))
    flagged = []
    for provider, routes in sorted(by_provider.items()):
        rolling = ROW_ONLY_PRICE_DEADLINES.get(provider, frozenset())
        expiring = [
            (deadline, route) for deadline, route in routes
            if deadline is not None
            and deadline <= (rolling_soon if getattr(route, "model_id", None) in rolling else soon)
            and not _sale_ends_by_itself(provider, deadline, now)
        ]
        if not expiring:
            continue
        deadline = min(deadline for deadline, _route in expiring)
        expired = deadline <= now
        if len(expiring) == len(routes):
            state = "expired" if expired else "expires within 48 hours"
            message = (
                f"catalog-freshness: {provider} {state}; deadline={deadline.isoformat()}. "
                "Repair discovery: fail-closed routing takes its models off sale at the deadline."
            )
        else:
            # A row-level price deadline (one model's promotion) ends only
            # that model's routes; the provider's other routes keep serving.
            models = ", ".join(sorted({route.model_id for _deadline, route in expiring}))
            window = (
                ROLLING_ROW_DEADLINE_WARNING_HOURS
                if all(getattr(route, "model_id", None) in rolling for _deadline, route in expiring)
                else CATALOG_FRESHNESS_WARNING_HOURS
            )
            message = (
                f"catalog-freshness: {provider} models {models} "
                f"{'expired' if expired else f'expire within {window} hours'}; "
                f"deadline={deadline.isoformat()}. Only these models' routes are affected; "
                "verify a current tariff and confirm the refreshed routes are eligible before resuming service."
            )
        ops_alert(message, fingerprint=["catalog-freshness", provider], tags={"route_provider": provider})
        flagged.append(provider)
    return flagged


def report_listed_retirements(now: dt.datetime | None = None) -> list[str]:
    """Once a day, name each Google model on sale whose listed retirement date
    is near while provider_lifecycle has no cutover for it, or whose cutover
    there is not the listed date (Google extended it, or took it back).

    A date that passed long ago is not repeated: the model's page says so, and
    the route tests take the model off sale when Google does turn it off.
    """
    now = now or dt.datetime.now(dt.UTC)
    if now.astimezone(dt.UTC).hour != DEGRADATION_DIGEST_HOUR_UTC:
        return []
    from trusted_router.catalog import MODEL_ENDPOINTS
    from trusted_router.listed_retirements import PROVIDER, listed_retirements, page_read_at
    from trusted_router.provider_lifecycle import provider_model_retired, provider_retirements
    from trusted_router.synthetic.alerts import ops_alert

    today = now.astimezone(dt.UTC).date()
    on_sale = {
        (endpoint.model_id, endpoint.upstream_id) for endpoint in MODEL_ENDPOINTS.values()
        if endpoint.provider == PROVIDER
        and not provider_model_retired(endpoint.provider, endpoint.model_id, endpoint.upstream_id, at=now)
    }
    entered: dict[str, set[dt.date]] = {}
    for retirement in provider_retirements():
        if retirement.provider == PROVIDER:
            for model_id in retirement.model_ids:
                entered.setdefault(model_id, set()).add(retirement.effective_at.astimezone(dt.UTC).date())
    listed, read_at = listed_retirements(), page_read_at()
    flagged = []
    for model_id, native in sorted(on_sale, key=str):
        if native not in listed:
            continue  # Google's page leaves out previews and partner models.
        date = listed[native].on
        ours = entered.get(model_id, set())
        if date in ours or (date is None and not ours):
            continue
        if not ours and date is not None and not (
            -LISTED_RETIREMENT_PAST_DAYS <= (date - today).days <= LISTED_RETIREMENT_WARNING_DAYS
        ):
            continue
        cutovers = ", ".join(str(day) for day in sorted(ours)) or "no cutover"
        ops_alert(
            f"listed-retirement: Google lists {date or 'no firm date'} for the retirement of {model_id} on Vertex; "
            f"provider_lifecycle has {cutovers}. Check Google's model versions page and correct our date.",
            fingerprint=["listed-retirement", PROVIDER, model_id, str(date)],
            tags={"route_provider": PROVIDER},
        )
        flagged.append(model_id)
    if read_at is None or now - read_at > dt.timedelta(days=LISTED_RETIREMENT_PAGE_STALE_DAYS):
        ops_alert(
            "listed-retirement: Google's model versions page was "
            f"{f'last read on {read_at.date()}' if read_at else 'never read'}, so new retirement dates go "
            "unseen. Repair scripts/pricing/vertex_retirements.py.",
            fingerprint=["listed-retirement", PROVIDER, "page-unread"],
            tags={"route_provider": PROVIDER},
        )
        flagged.append(PROVIDER)
    return flagged


def report_image_generation_failures(samples: list[SyntheticProbeSample]) -> None:
    """Report only image routes whose full confirmation batch failed."""
    grouped: dict[tuple[str, str], list[SyntheticProbeSample]] = {}
    for sample in samples:
        if sample.probe_type != "image_generation":
            continue
        provider = sample.selected_provider or sample.provider or "unknown"
        model = sample.selected_model or sample.model or "unknown"
        grouped.setdefault((provider, model), []).append(sample)

    confirmed_failures = [
        route_samples[-1]
        for route_samples in grouped.values()
        if route_samples and all(sample.status != "up" for sample in route_samples)
    ]
    if not confirmed_failures:
        return
    try:
        import sentry_sdk
    except ImportError:
        return

    for sample in confirmed_failures:
        provider = sample.selected_provider or sample.provider or "unknown"
        model = sample.selected_model or sample.model or "unknown"
        error_type = sample.error_type or "unknown"
        message = (
            f"image-generation-canary: {provider}/{model} failed "
            f"({error_type}, HTTP {sample.http_status or 'none'})"
        )
        with sentry_sdk.push_scope() as scope:
            scope.fingerprint = ["image-generation-canary", provider, model]
            scope.set_tag("route_provider", provider)
            scope.set_tag("route_model", model)
            scope.set_tag("probe_error_type", error_type)
            sentry_sdk.capture_message(message, level="error")


def report_media_route_failures(samples: list[SyntheticProbeSample]) -> None:
    """Alert on each media route that failed every try: two, or one for music."""
    from trusted_router.synthetic.alerts import ops_alert
    from trusted_router.synthetic.components import MEDIA_ROUTE_PROBE_TYPES

    by_route: dict[tuple[str, str, str], list[SyntheticProbeSample]] = {}
    for sample in samples:
        if sample.probe_type in MEDIA_ROUTE_PROBE_TYPES:
            key = (sample.provider or "unknown", sample.probe_type, sample.model or "unknown")
            by_route.setdefault(key, []).append(sample)
    for (provider, probe_type, model), tries in by_route.items():
        if any(sample.status == "up" for sample in tries):
            continue
        # One failed try alone: the second worked and feeds the public row.
        # Music is not tried twice, because each try pays for a whole piece.
        if len(tries) < 2 and probe_type != "music_route":
            continue
        ops_alert(
            f"media-route-check: {provider} {probe_type} failed{' twice' if len(tries) > 1 else ''}: {model} "
            f"({tries[-1].error_type or 'unknown'}, HTTP {tries[-1].http_status or 'none'})",
            fingerprint=["media-route-check", provider, probe_type, model],
            tags={"route_provider": provider},
        )


def report_video_generation_failures(samples: list[SyntheticProbeSample]) -> None:
    """Emit at most one grouped alert for each failed daily video canary."""
    failures = [
        sample
        for sample in samples
        if sample.probe_type == "video_generation" and sample.status != "up"
    ]
    if not failures:
        return
    try:
        import sentry_sdk
    except ImportError:
        return

    for sample in failures:
        provider = sample.selected_provider or sample.provider or "unknown"
        model = sample.selected_model or sample.model or "unknown"
        error_type = sample.error_type or "unknown"
        message = (
            f"video-generation-canary: {provider}/{model} failed "
            f"({error_type}, HTTP {sample.http_status or 'none'})"
        )
        with sentry_sdk.push_scope() as scope:
            scope.fingerprint = ["video-generation-canary", provider, model]
            scope.set_tag("route_provider", provider)
            scope.set_tag("route_model", model)
            scope.set_tag("probe_error_type", error_type)
            sentry_sdk.capture_message(message, level="error")


def _parse_created_at(value: str) -> dt.datetime | None:
    try:
        parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.UTC)
    return parsed.astimezone(dt.UTC)
