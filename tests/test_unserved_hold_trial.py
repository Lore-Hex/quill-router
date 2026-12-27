"""A route whose hold just lifted is on trial, and one outage is one issue.

Sentry QUILL-ROUTER-PJ: the hold on Chutes' dealignai/glm-5.3-flash-uncensored
lifted 2026-12-17 10:57Z. Its next four probes (20:41, 01:01, 05:01, 07:39Z)
all failed, and so did customer requests to it for 22 hours, but a hold needed
six failed probes and one route gets only a few a day. Meanwhile the
availability page counted the failures from before the hold, so it fired on
the first new probe and went quiet once those left the 48-hour window.
"""

from __future__ import annotations

import datetime as dt
import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from trusted_router import unserved_route_hold_plan as plan
from trusted_router.provider_manifest_policy import (
    UNSERVED_ROUTE_HOLD_COUNT_FIELD,
    UNSERVED_ROUTE_LIFTED_AT_FIELD,
)
from trusted_router.provider_reliability import PROVIDER_FUNDING_ERROR_TYPE
from trusted_router.storage_models import ProviderBenchmarkSample
from trusted_router.synthetic import route_health
from trusted_router.synthetic.route_health import (
    TRIAL_MIN_SAMPLES,
    TRIAL_MIN_SPAN,
    UNSERVED_MIN_SAMPLES,
    UnservedRoute,
    evaluate_route_health,
    evaluate_unserved_routes,
)

ROUTE = ("chutes", "dealignai/glm-5.3-flash-uncensored")
SIBLING = ("chutes", "moonshotai/kimi-k3")
LIFTED = dt.datetime(2026, 12, 17, 10, 57, 19, tzinfo=dt.UTC)
BEFORE_HOLD = [
    dt.datetime(2026, 12, 16, 6, 1, 43, tzinfo=dt.UTC),
    dt.datetime(2026, 12, 16, 6, 50, 33, tzinfo=dt.UTC),
    dt.datetime(2026, 12, 16, 7, 38, 45, tzinfo=dt.UTC),
    dt.datetime(2026, 12, 16, 8, 30, 0, tzinfo=dt.UTC),
    dt.datetime(2026, 12, 16, 9, 21, 52, tzinfo=dt.UTC),
]
AFTER_LIFT = [
    dt.datetime(2026, 12, 17, 20, 41, 50, tzinfo=dt.UTC),
    dt.datetime(2026, 12, 18, 1, 1, 1, tzinfo=dt.UTC),
    dt.datetime(2026, 12, 18, 5, 1, 44, tzinfo=dt.UTC),
    dt.datetime(2026, 12, 18, 7, 39, 58, tzinfo=dt.UTC),
]


def _iso(value: dt.datetime) -> str:
    return value.astimezone(dt.UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _sample(
    route: tuple[str, str], created: dt.datetime, *, status: str = "error",
    error_type: str = "provider_error", error_status: int | None = 502,
) -> ProviderBenchmarkSample:
    provider, model = route
    ok = status == "success"
    return ProviderBenchmarkSample(
        id=f"{model}-{_iso(created)}-{status}", model=model, provider=provider,
        provider_name=provider, status=status, usage_type="Credits", streamed=True,
        error_type=None if ok else error_type, error_status=None if ok else error_status,
        source="synthetic", created_at=_iso(created),
    )


class _Store:
    def __init__(self, samples: list[ProviderBenchmarkSample]) -> None:
        self.samples = samples

    def provider_route_benchmark_samples(
        self, *, cutoff: str, per_route_limit: int, limit: int,
    ) -> list[ProviderBenchmarkSample]:
        rows = [sample for sample in self.samples if sample.created_at >= cutoff]
        return sorted(rows, key=lambda sample: sample.created_at, reverse=True)[:limit]


def _evaluate(
    failures: list[dt.datetime], now: dt.datetime, *, lifted: bool = True,
    extra: list[ProviderBenchmarkSample] | None = None, sibling: bool = True, **kwargs: Any,
) -> list[UnservedRoute]:
    samples = [_sample(ROUTE, when, **kwargs) for when in failures] + (extra or [])
    if sibling:
        samples.append(_sample(SIBLING, now - dt.timedelta(minutes=5), status="success"))
    return evaluate_unserved_routes(
        _Store(samples), routes=[ROUTE, SIBLING], now=now,  # type: ignore[arg-type]
        lifted={ROUTE: LIFTED} if lifted else {},
    )


def test_the_chutes_route_is_held_again_on_its_third_failure_after_the_lift() -> None:
    assert _evaluate([*BEFORE_HOLD, *AFTER_LIFT[:2]], AFTER_LIFT[1] + dt.timedelta(minutes=5)) == []
    (held,) = _evaluate([*BEFORE_HOLD, *AFTER_LIFT[:3]], AFTER_LIFT[2] + dt.timedelta(minutes=5))
    assert (held.provider, held.model) == ROUTE
    assert held.trial_only and held.trial_lifted_at == _iso(LIFTED) and held.samples == TRIAL_MIN_SAMPLES and held.kind == "unavailable"
    assert held.first_failure_at == _iso(AFTER_LIFT[0])
    # A later failure keeps the episode.
    (later,) = _evaluate([*BEFORE_HOLD, *AFTER_LIFT], AFTER_LIFT[3] + dt.timedelta(hours=1))
    assert later.first_failure_at == held.first_failure_at


def test_a_route_that_was_never_held_still_needs_the_full_streak() -> None:
    assert TRIAL_MIN_SAMPLES < UNSERVED_MIN_SAMPLES
    assert _evaluate(AFTER_LIFT, AFTER_LIFT[3] + dt.timedelta(minutes=5), lifted=False) == []


@pytest.mark.parametrize("success_at", [
    LIFTED + dt.timedelta(hours=1),
    AFTER_LIFT[1] + dt.timedelta(hours=1),
])
def test_one_success_since_the_lift_ends_the_trial(success_at: dt.datetime) -> None:
    served = _sample(ROUTE, success_at, status="success")
    assert _evaluate(AFTER_LIFT, AFTER_LIFT[3] + dt.timedelta(minutes=5), extra=[served]) == []


def test_a_failure_of_our_own_since_the_lift_is_not_trial_evidence() -> None:
    ours = _sample(
        ROUTE, LIFTED + dt.timedelta(hours=1), status="unsupported",
        error_type="probe_config_error", error_status=400,
    )
    assert _evaluate(AFTER_LIFT, AFTER_LIFT[3] + dt.timedelta(minutes=5), extra=[ours]) == []


def test_a_burst_and_a_provider_wide_failure_do_not_hold_a_route_on_trial() -> None:
    start = AFTER_LIFT[0]
    burst = [start + dt.timedelta(minutes=10 * i) for i in range(5)]
    assert burst[-1] - burst[0] < TRIAL_MIN_SPAN
    assert _evaluate(burst, burst[-1] + dt.timedelta(minutes=5)) == []
    assert _evaluate(AFTER_LIFT, AFTER_LIFT[3] + dt.timedelta(minutes=5), sibling=False) == []


def test_an_old_success_since_the_lift_still_ends_the_trial() -> None:
    now = LIFTED + dt.timedelta(hours=55)
    failures = [now - dt.timedelta(hours=hours) for hours in (35, 21, 7)]
    served = _sample(ROUTE, now - dt.timedelta(hours=49), status="success")
    assert _evaluate(failures, now, extra=[served]) == []
    # Without it the same failures qualify, so it is the success that counts.
    (held,) = _evaluate(failures, now)
    assert held.trial_lifted_at


def test_the_longer_read_does_not_loosen_the_full_rules() -> None:
    # Five failures within 48 hours and a sixth before them: no alert rule
    # flags that, so a hold on it would be placed with nothing said.
    now = LIFTED + dt.timedelta(days=30)
    failures = [now - dt.timedelta(hours=hours) for hours in (55, 44, 33, 22, 11, 1)]
    assert _evaluate(failures, now, lifted=False) == []


def test_a_long_pause_after_the_lift_does_not_end_the_trial() -> None:
    now = LIFTED + dt.timedelta(hours=31)
    failures = [now - dt.timedelta(hours=hours) for hours in (26, 7, 4, 1)]
    (held,) = _evaluate(failures, now)
    assert held.trial_lifted_at and held.samples == 3 and held.first_failure_at == _iso(failures[1])


def test_a_trials_kind_does_not_change_as_its_first_refusal_ages() -> None:
    failures = [LIFTED + dt.timedelta(hours=hours) for hours in (2, 15, 28, 41)]
    for hours in (49, 51):
        (held,) = _evaluate(
            failures, LIFTED + dt.timedelta(hours=hours),
            status="unsupported", error_type="unsupported_route", error_status=404,
        )
        assert held.kind == "unserved" and held.trial_lifted_at


def test_the_longer_read_finds_no_older_sibling_proof_either() -> None:
    now = LIFTED + dt.timedelta(days=30)
    failures = [now - dt.timedelta(hours=hours) for hours in (11, 9, 7, 5, 3, 1)]
    for failed_since, held in ((47, 1), (48, 0)):
        sibling = [_sample(SIBLING, now - dt.timedelta(hours=5), status="success")]
        sibling += [_sample(SIBLING, now - dt.timedelta(minutes=5 * i)) for i in range(1, failed_since + 1)]
        found = _evaluate(failures, now, lifted=False, sibling=False, extra=sibling)
        assert [(route.provider, route.model) for route in found] == [ROUTE] * held


def test_a_trial_is_announced_once_however_long_it_lasts() -> None:
    from trusted_router.synthetic.alerts import alerts_once

    # Hourly failures for 90 hours: past the full rules' 48 hours and 48
    # samples, where their own first failure starts to move.
    failures = [LIFTED + dt.timedelta(hours=1 + i) for i in range(90)]
    flag = route_health.RouteHealthFlag(*ROUTE, 6, 6, 1.0, "provider_error", None, kind="availability")
    repeats: set[str] = set()
    for count in range(6, 91, 3):
        now = failures[count - 1] + dt.timedelta(minutes=5)
        (held,) = _evaluate(failures[:count], now)
        assert held.trial_lifted_at == _iso(LIFTED)
        with alerts_once(lambda key: key[0] == "route-hold-repeat" and bool(repeats.add(key[-1]))):
            route_health.report_route_holds([flag], {ROUTE: held}, {ROUTE: 2}, now=now)
    assert repeats == {f"lift={_iso(LIFTED)}"}


def test_the_longer_read_gives_the_full_rules_no_extra_samples() -> None:
    # 49 failures in 40 hours. The newest 48 hold five HTTP errors, one short
    # of an outage; the sixth is the dropped one.
    now = LIFTED + dt.timedelta(days=30)
    rows = []
    for i in range(49):
        when = now - dt.timedelta(minutes=5 + 49 * i)
        if i in (0, 10, 20, 30, 40, 48):
            rows.append(_sample(ROUTE, when))
        else:
            rows.append(_sample(ROUTE, when, status="unsupported",
                                error_type="unsupported_route", error_status=404))
    assert _evaluate([], now, lifted=False, extra=rows) == []
    # A probe stamped just ahead of our clock still takes one of the 48.
    ahead = _sample(ROUTE, now + dt.timedelta(seconds=2))
    six = [_sample(ROUTE, now - dt.timedelta(hours=hours)) for hours in (10, 8, 7, 6, 5, 4)]
    assert len(_evaluate([], now, lifted=False, extra=six)) == 1
    filler = [_sample(ROUTE, now + dt.timedelta(seconds=2 + i)) for i in range(1, 43)]
    assert _evaluate([], now, lifted=False, extra=[ahead, *filler, *six]) == []


def test_only_a_trial_hold_no_alert_rule_announces_gets_its_own_flag() -> None:
    def held(trial: bool) -> dict[tuple[str, str], UnservedRoute]:
        return {ROUTE: UnservedRoute(
            *ROUTE, samples=6, first_failure_at=_iso(LIFTED), last_failure_at=_iso(AFTER_LIFT[0]),
            error_types=("provider_error",), kind="unavailable",
            trial_lifted_at=_iso(LIFTED) if trial else "",
        )}

    def flag(kind: str) -> route_health.RouteHealthFlag:
        return route_health.RouteHealthFlag(*ROUTE, 6, 6, 1.0, "provider_error", None, kind=kind)

    def added(kind: str | None, *, trial: bool) -> int:
        return len(route_health.trial_hold_flags([flag(kind)] if kind else [], held(trial)))

    for kind in (None, "degradation", "configuration"):
        assert added(kind, trial=True) == 1
    for kind in ("availability", "structural"):
        assert added(kind, trial=True) == 0
    assert added(None, trial=False) == 0


def test_an_older_failure_still_keeps_an_out_of_funds_outage_paging() -> None:
    # The pause ends the streak, not the evidence that more than funds is wrong.
    now = dt.datetime.now(dt.UTC)
    samples = [_sample(ROUTE, now - dt.timedelta(hours=33), error_type="empty_stream", error_status=None)]
    samples += [
        _sample(ROUTE, now - dt.timedelta(hours=hours), error_type=PROVIDER_FUNDING_ERROR_TYPE, error_status=429)
        for hours in (14, 11, 8, 5, 1)
    ]
    samples.append(_sample(ROUTE, now - dt.timedelta(hours=3), error_type="ReadTimeout", error_status=None))
    assert [flag.kind for flag in _flags(samples)] == ["availability"]


def test_the_hold_alert_names_the_error_the_hold_rests_on(monkeypatch: pytest.MonkeyPatch) -> None:
    messages: list[str] = []
    monkeypatch.setattr(
        "trusted_router.synthetic.alerts.ops_alert",
        lambda message, **_kwargs: bool(messages.append(message)),
    )
    now = AFTER_LIFT[2] + dt.timedelta(minutes=5)
    (held,) = _evaluate(AFTER_LIFT[:3], now)
    older = route_health.RouteHealthFlag(*ROUTE, 9, 9, 1.0, "empty_stream", None)
    route_health.report_route_holds([older], {ROUTE: held}, {ROUTE: 2}, now=now)
    assert len(messages) == 1 and "(latest: provider_error, HTTP 502)" in messages[0]


def test_a_success_the_sample_limit_may_have_dropped_gives_no_trial(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # With a limit of 48, a success just before 47 refusals and a newest 502
    # is the 49th sample, which the read drops.
    monkeypatch.setattr(route_health, "_HOLD_SAMPLES_PER_ROUTE_LIMIT", 48)
    start = LIFTED + dt.timedelta(hours=1)
    refusals = [
        _sample(ROUTE, start + dt.timedelta(minutes=30 * i), status="unsupported",
                error_type="unsupported_route", error_status=404)
        for i in range(1, 48)
    ]
    newest = start + dt.timedelta(hours=24)
    rows = [_sample(ROUTE, newest), *reversed(refusals)]
    assert len(rows) == route_health._HOLD_SAMPLES_PER_ROUTE_LIMIT  # noqa: SLF001
    assert _evaluate([], newest + dt.timedelta(minutes=5), extra=rows) == []
    # One fewer, and the read proves there was nothing else since the lift.
    (held,) = _evaluate([], newest + dt.timedelta(minutes=5), extra=rows[:-1])
    assert held.trial_lifted_at


def test_failures_running_on_from_before_the_lift_are_judged_by_the_full_rules() -> None:
    # A manual or short hold leaves no pause in probing. One outage must not
    # change its first failure, its episode, when the trial would qualify.
    before = [LIFTED - dt.timedelta(hours=hours) for hours in (9, 7, 5, 3)]
    after = [LIFTED + dt.timedelta(hours=hours) for hours in (1, 3, 5)]
    (full,) = _evaluate([*before, *after[:2]], after[1] + dt.timedelta(minutes=5))
    (later,) = _evaluate([*before, *after], after[2] + dt.timedelta(minutes=5))
    assert not full.trial_lifted_at and not later.trial_lifted_at
    assert full.first_failure_at == later.first_failure_at == _iso(before[0])


def test_the_overdue_alert_waits_for_the_full_rule_and_keeps_its_clock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent: list[list[str]] = []
    monkeypatch.setattr(
        "trusted_router.synthetic.alerts.ops_alert",
        lambda _message, *, fingerprint, **_kwargs: bool(sent.append(fingerprint)),
    )
    start = LIFTED + dt.timedelta(hours=1)
    failures = [start + dt.timedelta(hours=2 * i) for i in range(6)]
    (early,) = _evaluate(failures[:3], failures[2] + dt.timedelta(minutes=5))
    (late,) = _evaluate(failures, failures[5] + dt.timedelta(minutes=5))
    assert early.trial_only and not late.trial_only and late.trial_lifted_at
    assert early.first_failure_at == late.first_failure_at == _iso(start)
    assert early.qualified_at == "" and late.qualified_at == _iso(failures[5])

    def kinds(held: UnservedRoute, hours: int, kind: str) -> list[str]:
        sent.clear()
        flag = route_health.RouteHealthFlag(*ROUTE, 6, 6, 1.0, "provider_error", None, kind=kind)
        route_health.report_route_holds(
            [flag], {ROUTE: held}, {ROUTE: 2}, now=failures[5] + dt.timedelta(hours=hours),
        )
        return [fingerprint[0] for fingerprint in sent]

    assert kinds(early, 11, "availability") == ["route-hold-repeat"]
    assert kinds(late, 7, "availability") == ["route-hold-repeat"]
    assert kinds(late, 9, "availability") == ["route-hold-repeat", "route-hold-not-applied"]
    # No alert rule dated this hold, so it is announced and never overdue.
    assert kinds(late, 9, "trial-hold") == ["route-hold-repeat"]


def test_refusals_since_the_lift_are_a_model_not_served_trial() -> None:
    (held,) = _evaluate(
        AFTER_LIFT[:3], AFTER_LIFT[2] + dt.timedelta(minutes=5),
        status="unsupported", error_type="unsupported_route", error_status=404,
    )
    assert held.trial_lifted_at and held.kind == "unserved"


@pytest.mark.parametrize(("judged", "held"), [
    (_iso(LIFTED), True),
    (_iso(LIFTED + dt.timedelta(hours=9)), False),  # another lift: a success may lie between
    (_iso(LIFTED - dt.timedelta(hours=9)), False),
    ("soon", False),  # unreadable
])
def test_the_refresh_confirms_a_trial_against_the_row_it_writes(
    tmp_path: Path, judged: str, held: bool,
) -> None:
    from scripts.pricing import unserved_route_holds as holds

    now = AFTER_LIFT[2] + dt.timedelta(minutes=30)
    payload = {"version": 1, "generated_at": _iso(now), "routes": [{
        "provider": ROUTE[0], "model": ROUTE[1], "trial_lifted_at": judged,
        "first_failure_at": _iso(AFTER_LIFT[0]),
        "last_failure_at": _iso(AFTER_LIFT[2]),
    }]}
    trials = holds.evidence_trials(payload)

    def refresh(at: dt.datetime) -> dict[str, Any]:
        _write_manifest(tmp_path, _iso(LIFTED))
        holds.apply_unserved_route_holds(
            holds.parse_evidence(payload, now=now), manifest_dir=tmp_path, now=at,
            last_failures=holds.evidence_last_failures(payload), trials=trials,
        )
        return json.loads((tmp_path / "chutes.json").read_text())["models"][0]

    row = refresh(now)
    assert row["routable"] is not held
    if held:
        assert row[UNSERVED_ROUTE_HOLD_COUNT_FIELD] == 2
    # The route health pass reaches the same answer.
    _write_manifest(tmp_path, _iso(LIFTED))
    assert plan.pending_unserved_route_hold_counts(
        {ROUTE}, manifest_dir=tmp_path, now=now, trials=trials,
    ) == ({ROUTE: 2} if held else {})
    # Cached evidence applied after the lift left REQUALIFY_WINDOW would be a
    # first hold, which three failures do not support.
    assert refresh(LIFTED + plan.REQUALIFY_WINDOW + dt.timedelta(minutes=1))["routable"] is True


def test_evidence_names_the_lift_of_a_trial() -> None:
    from scripts.pricing.unserved_route_holds import evidence_trials

    def trials(**extra: Any) -> dict[tuple[str, str], dt.datetime | None]:
        return evidence_trials({"routes": [{"provider": "p", "model": "m", **extra}]})

    assert trials() == trials(trial_lifted_at=None) == {}
    assert trials(trial_lifted_at=_iso(LIFTED)) == {("p", "m"): LIFTED}
    assert trials(trial_lifted_at=True) == {("p", "m"): None}


def test_an_unconfirmed_trial_does_not_bring_evidence_under_the_route_cap() -> None:
    evidence = {("p", f"m{i}") for i in range(plan.MAX_ROUTES)} | {ROUTE}
    kept, notes = plan.drop_unproven_trials(evidence, [], {ROUTE: LIFTED}, now=LIFTED)
    assert kept == evidence and notes == []


def _write_manifest(directory: Path, lifted_at: str, *, routable: bool = True) -> None:
    rows: list[dict[str, Any]] = [
        {"id": model, "model_type": "chat", "endpoints": ["chat/completions"],
         "input_token_price_per_m": 100_000, "output_token_price_per_m": 200_000}
        for model in (ROUTE[1], SIBLING[1], "qwen/qwen3-14b", "z-ai/glm-5.2")
    ]
    rows[0].update({
        "routable": routable, UNSERVED_ROUTE_HOLD_COUNT_FIELD: 1, UNSERVED_ROUTE_LIFTED_AT_FIELD: lifted_at,
    })
    (directory / "chutes.json").write_text(json.dumps({"models": rows}), encoding="utf-8")


def test_recently_lifted_routes_reads_only_usable_lifts(tmp_path: Path) -> None:
    now = LIFTED + dt.timedelta(hours=20)
    _write_manifest(tmp_path, _iso(LIFTED))
    assert plan.recently_lifted_routes(manifest_dir=tmp_path, now=now) == {ROUTE: LIFTED}
    _write_manifest(tmp_path, _iso(LIFTED), routable=False)
    assert plan.recently_lifted_routes(manifest_dir=tmp_path, now=now) == {}
    for stamp in (
        "not a time", _iso(now + dt.timedelta(minutes=1)),
        _iso(now - plan.REQUALIFY_WINDOW - dt.timedelta(minutes=1)),
    ):
        _write_manifest(tmp_path, stamp)
        assert plan.recently_lifted_routes(manifest_dir=tmp_path, now=now) == {}


def _flags(samples: list[ProviderBenchmarkSample]) -> list[route_health.RouteHealthFlag]:
    return evaluate_route_health(_Store(samples), routes=[ROUTE])  # type: ignore[arg-type]


def test_availability_does_not_count_failures_from_before_the_hold() -> None:
    # 21:01Z: five failures before the hold plus one after the lift are not
    # six consecutive failures of one outage. Shifted to the evaluator's clock.
    shift = dt.datetime.now(dt.UTC) - dt.datetime(2026, 12, 17, 21, 1, tzinfo=dt.UTC)
    assert _flags([_sample(ROUTE, when + shift) for when in [*BEFORE_HOLD, AFTER_LIFT[0]]]) == []


def test_a_refusal_inside_an_outage_is_a_probe_not_a_pause() -> None:
    now = dt.datetime.now(dt.UTC)
    failures = [_sample(ROUTE, now - dt.timedelta(hours=hours)) for hours in (25, 24, 23, 5, 3, 1)]
    refusal = _sample(
        ROUTE, now - dt.timedelta(hours=14), status="unsupported",
        error_type="unsupported_route", error_status=404,
    )
    assert _flags(failures) == []
    assert [flag.kind for flag in _flags([*failures, refusal])] == ["availability"]


# --- the hourly pass --------------------------------------------------------


@pytest.fixture(autouse=True)
def _isolated(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    from trusted_router.routes.internal import synthetic as synthetic_routes

    monkeypatch.setattr(plan, "provider_model_retired", lambda *args, **kwargs: False)
    synthetic_routes._OPERATION_RATE_LIMITS.reset()  # noqa: SLF001
    yield
    synthetic_routes._OPERATION_RATE_LIMITS.reset()  # noqa: SLF001


@pytest.mark.parametrize("configuration", [False, True])
def test_a_trial_hold_is_announced_although_no_alert_rule_announces_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, configuration: bool,
) -> None:
    import sentry_sdk

    from tests.test_synthetic_monitoring import _benchmark_ingest_settings
    from trusted_router.main import create_app
    from trusted_router.routes.internal import synthetic as synthetic_routes

    now = dt.datetime.now(dt.UTC)
    _write_manifest(tmp_path, _iso(now - dt.timedelta(hours=20)))
    samples = [_sample(ROUTE, now - dt.timedelta(hours=hours)) for hours in (10, 6, 1)]
    samples.append(_sample(SIBLING, now - dt.timedelta(minutes=5), status="success"))
    store = _Store(samples)
    routes = frozenset((ROUTE[0], model) for model in (ROUTE[1], SIBLING[1], "qwen/qwen3-14b", "z-ai/glm-5.2"))
    monkeypatch.setattr(plan, "PACKAGED_MANIFEST_DIR", tmp_path)
    monkeypatch.setattr(synthetic_routes, "probed_routes", lambda: routes)
    monkeypatch.setattr(synthetic_routes, "report_catalog_freshness", lambda: None)
    monkeypatch.setattr(synthetic_routes, "report_stuck_price_lists", lambda: None)
    monkeypatch.setattr(synthetic_routes, "report_listed_retirements", lambda: None)
    assert evaluate_route_health(store, routes=sorted(routes)) == []  # type: ignore[arg-type]
    # A configuration flag pages as itself and never announces the hold.
    flags = [route_health.RouteHealthFlag(
        *ROUTE, 8, 8, 1.0, "unsupported_route", None, kind="configuration",
    )] if configuration else []
    monkeypatch.setattr(synthetic_routes, "evaluate_route_health", lambda _store: list(flags))
    monkeypatch.setattr(
        synthetic_routes, "evaluate_unserved_routes",
        lambda _store: evaluate_unserved_routes(store, routes=sorted(routes)),  # type: ignore[arg-type]
    )
    sent: list[tuple[list[str], str]] = []
    monkeypatch.setattr(sentry_sdk, "capture_message", lambda message, **_kwargs: sent.append(
        (list(sentry_sdk.get_current_scope()._fingerprint or []), message),  # noqa: SLF001
    ))
    client = TestClient(create_app(_benchmark_ingest_settings(), init_observability=False))
    for _monitor in range(2):
        response = client.post(
            "/v1/internal/synthetic/route-health",
            headers={"x-trustedrouter-internal-token": "test-observer-secret"},
        )
        assert response.status_code == 200
    ((fingerprint, message),) = [event for event in sent if event[0][1].startswith("route-hold")]
    assert len(sent) == 1 + len(flags)
    assert fingerprint == ["ops-alert", "route-hold-repeat", *ROUTE]
    assert "this is hold 2" in message and "(latest: provider_error, HTTP 502)" in message


def test_filing_the_hold_under_the_outage_keeps_the_holds_own_claim() -> None:
    # The claim key outlives a deploy, so a hold announced before it is not
    # announced again after it.
    from trusted_router.synthetic.alerts import alerts_once

    route = UnservedRoute(
        *ROUTE, samples=6, first_failure_at="2026-12-16T01:00:00Z", last_failure_at="2026-12-16T09:00:00Z",
        error_types=("provider_error",), kind="unavailable", qualified_at="2026-12-16T09:00:00Z",
    )
    flag = route_health.RouteHealthFlag(*ROUTE, 6, 6, 1.0, "provider_error", None, kind="availability")
    claims: list[list[str]] = []
    with alerts_once(lambda key: bool(claims.append(key))):
        route_health.report_route_holds(
            [flag], {ROUTE: route}, {ROUTE: 1}, now=dt.datetime(2026, 12, 16, 9, 30, tzinfo=dt.UTC),
        )
    assert claims == [["route-hold", *ROUTE, "episode=2026-12-16T01:00:00Z;stage=0"]]
