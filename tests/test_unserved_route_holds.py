"""Listed routes the provider refuses to serve: evidence, endpoint and refresh hold."""

from __future__ import annotations

import dataclasses
import datetime as dt
import json
from pathlib import Path
from typing import Any

import pytest

from scripts.pricing import unserved_route_holds as holds
from tests.provider_holds import row_on_unserved_route_hold
from trusted_router.provider_manifest_policy import (
    UNSERVED_ROUTE_HOLD_REASON,
    UNSERVED_ROUTE_PRIOR_REASON_FIELD,
    UNSERVED_ROUTE_PRIOR_ROUTABLE_FIELD,
    provider_manifest_canary_quarantine_valid_until,
)
from trusted_router.storage_models import ProviderBenchmarkSample
from trusted_router.synthetic import route_health
from trusted_router.synthetic.route_health import evaluate_unserved_routes

NOW = dt.datetime(2026, 11, 11, 18, 0, tzinfo=dt.UTC)


def _sample(
    provider: str,
    model: str,
    *,
    minutes_ago: int,
    status: str = "unsupported",
    error_type: str | None = "unsupported_route",
    error_status: int | None = 404,
    source: str = "synthetic",
) -> ProviderBenchmarkSample:
    created = NOW - dt.timedelta(minutes=minutes_ago)
    return ProviderBenchmarkSample(
        id=f"{provider}-{model}-{minutes_ago}-{status}",
        model=model,
        provider=provider,
        provider_name=provider,
        status=status,
        usage_type="Credits",
        streamed=True,
        error_type=None if status == "success" else error_type,
        error_status=None if status == "success" else error_status,
        source=source,
        created_at=created.isoformat().replace("+00:00", "Z"),
    )


def _streak(provider: str, model: str, *, count: int = 7, every: int = 35, newest: int = 10,
            **kwargs: Any) -> list[ProviderBenchmarkSample]:
    return [_sample(provider, model, minutes_ago=newest + i * every, **kwargs) for i in range(count)]


def _sibling_success(provider: str = "phala", model: str = "other/model") -> ProviderBenchmarkSample:
    return _sample(provider, model, minutes_ago=20, status="success")


class _Store:
    def __init__(self, samples: list[ProviderBenchmarkSample]) -> None:
        self.samples = samples

    def provider_route_benchmark_samples(
        self, *, cutoff: str, per_route_limit: int, limit: int,
    ) -> list[ProviderBenchmarkSample]:
        rows = sorted(
            (sample for sample in self.samples if sample.created_at >= cutoff),
            key=lambda sample: sample.created_at, reverse=True,
        )
        counts: dict[tuple[str, str], int] = {}
        selected = []
        for sample in rows:
            route = (sample.provider, sample.model)
            if counts.get(route, 0) < per_route_limit:
                counts[route] = counts.get(route, 0) + 1
                selected.append(sample)
        return selected[:limit]


def _evaluate(samples: list[ProviderBenchmarkSample],
              routes: list[tuple[str, str]] | None = None) -> list[tuple[str, str]]:
    found = evaluate_unserved_routes(
        _Store(samples),  # type: ignore[arg-type]
        routes=routes or [("phala", "z-ai/glm-5.1"), ("phala", "other/model")],
        now=NOW,
    )
    return [(route.provider, route.model) for route in found]


# --- evidence ---------------------------------------------------------------


def test_sustained_model_not_served_streak_is_evidence() -> None:
    samples = _streak("phala", "z-ai/glm-5.1") + [_sibling_success()]
    found = evaluate_unserved_routes(
        _Store(samples), routes=[("phala", "z-ai/glm-5.1"), ("phala", "other/model")], now=NOW,  # type: ignore[arg-type]
    )
    assert [(route.provider, route.model) for route in found] == [("phala", "z-ai/glm-5.1")]
    assert found[0].samples == 7
    assert found[0].error_types == ("unsupported_route",)


def test_streak_shorter_than_three_hours_is_not_evidence() -> None:
    # Seven failures in 90 minutes: the route-configuration alert fires, the hold does not.
    assert _evaluate(_streak("phala", "z-ai/glm-5.1", every=15) + [_sibling_success()]) == []


def test_too_few_or_stale_failures_are_not_evidence() -> None:
    assert _evaluate(_streak("phala", "z-ai/glm-5.1", count=5, every=60) + [_sibling_success()]) == []
    stale = int(route_health.UNSERVED_MAX_AGE.total_seconds() // 60) + 60
    assert _evaluate(_streak("phala", "z-ai/glm-5.1", newest=stale) + [_sibling_success()]) == []


def test_a_recent_success_breaks_the_streak() -> None:
    samples = _streak("phala", "z-ai/glm-5.1", newest=30) + [
        _sample("phala", "z-ai/glm-5.1", minutes_ago=5, status="success"), _sibling_success(),
    ]
    assert _evaluate(samples) == []


@pytest.mark.parametrize(("error_type", "error_status"), [
    ("ConnectError", None), ("ReadTimeout", None), ("rate_limited", 429),
    ("upstream_error", 502), ("upstream_error", 503), ("probe_config_error", 400),
])
def test_transient_quota_and_probe_config_classes_are_not_evidence(
    error_type: str, error_status: int | None,
) -> None:
    samples = _streak("phala", "z-ai/glm-5.1", status="error", error_type=error_type,
                      error_status=error_status) + [_sibling_success()]
    assert _evaluate(samples) == []
    # One transient failure at the head of an otherwise unserved streak breaks it too.
    mixed = _streak("phala", "z-ai/glm-5.1", newest=30) + [
        _sample("phala", "z-ai/glm-5.1", minutes_ago=5, status="error", error_type=error_type,
                error_status=error_status),
        _sibling_success(),
    ]
    assert _evaluate(mixed) == []


def test_without_a_sibling_success_nothing_is_evidence() -> None:
    # A provider-wide auth or adapter failure must never hold routes one by one.
    assert _evaluate(_streak("phala", "z-ai/glm-5.1")) == []
    auth = _streak("phala", "z-ai/glm-5.1", error_type="provider_auth_config", error_status=403)
    assert _evaluate(auth) == []
    # A sibling success older than the window is not proof the key works now.
    old_sibling = _sample("phala", "other/model", minutes_ago=7 * 60, status="success")
    assert _evaluate(_streak("phala", "z-ai/glm-5.1") + [old_sibling]) == []


def test_a_sibling_success_from_before_the_break_proves_nothing() -> None:
    # Key revoked: every route starts failing; the last sibling success predates it.
    before_break = _sample("phala", "other/model", minutes_ago=240, status="success")
    samples = _streak("phala", "z-ai/glm-5.1", every=35, newest=10) + [before_break]
    assert _evaluate(samples) == []


def test_passed_through_capacity_status_is_not_evidence() -> None:
    # A 503/429 whose body says model_not_available is still capacity.
    for status in (429, 503):
        samples = _streak("phala", "z-ai/glm-5.1", error_status=status) + [_sibling_success()]
        assert _evaluate(samples) == []


def test_a_non_probe_success_would_still_break_the_streak() -> None:
    # The stores return synthetic probes only, so production never passes a
    # live sample here. Pinned defensively: if one ever arrives, a success
    # must break the streak rather than be ignored.
    samples = _streak("phala", "z-ai/glm-5.1", newest=30) + [
        _sample("phala", "z-ai/glm-5.1", minutes_ago=5, status="success", source="live"),
        _sibling_success(),
    ]
    assert _evaluate(samples) == []


def test_failures_from_before_a_hold_do_not_rearm_a_lifted_route() -> None:
    # Six old failures, a 26h gap while the route was held, then one new failure.
    old = _streak("phala", "z-ai/glm-5.1", newest=27 * 60)
    samples = [*old, _sample("phala", "z-ai/glm-5.1", minutes_ago=10), _sibling_success()]
    assert _evaluate(samples) == []


def test_per_model_403_counts_when_the_same_key_serves_a_sibling() -> None:
    samples = _streak("lyceum", "moonshotai/kimi-k3.1-pro", error_type="provider_auth_config",
                      error_status=403) + [_sibling_success("lyceum", "z-ai/glm-5.3")]
    routes = [("lyceum", "moonshotai/kimi-k3.1-pro"), ("lyceum", "z-ai/glm-5.3")]
    assert _evaluate(samples, routes) == [("lyceum", "moonshotai/kimi-k3.1-pro")]


def test_a_replaced_key_does_not_hold_the_routes_not_probed_since() -> None:
    # The shared key died for both models. After it was replaced the sibling
    # was served, and this route has not had a probe yet.
    refused = {"error_type": "provider_auth_config", "error_status": 401}
    route, sibling = ("inceptron", "z-ai/glm-5.3"), ("inceptron", "moonshotai/kimi-k2.6")
    outage = [
        *_streak(*route, newest=60, **refused), *_streak(*sibling, newest=70, **refused),
    ]
    recovered = _sample(*sibling, minutes_ago=20, status="success")
    assert _evaluate([*outage, recovered], [route, sibling]) == []
    # Refused again while the same key serves the sibling: this route alone.
    again = _sample(*route, minutes_ago=10, **refused)
    assert _evaluate([*outage, recovered, again], [route, sibling]) == [route]


def test_a_model_not_found_answer_needs_no_later_refusal() -> None:
    # The provider read the key and named the model, so the order of the
    # sibling's success does not matter.
    samples = _streak("phala", "z-ai/glm-5.1", newest=60) + [_sibling_success()]
    assert _evaluate(samples) == [("phala", "z-ai/glm-5.1")]


def test_non_synthetic_samples_and_unconfigured_routes_are_ignored() -> None:
    samples = _streak("phala", "z-ai/glm-5.1", source="live") + [_sibling_success()]
    assert _evaluate(samples) == []
    assert _evaluate(_streak("phala", "z-ai/glm-5.1") + [_sibling_success()],
                     routes=[("phala", "other/model")]) == []


# --- production probe cadence ----------------------------------------------
#
# Configured-route probes are random rotation picks, so one route is probed a
# few times a day at irregular intervals. #2504's six-hour gap and two-hour
# freshness bounds rejected every real streak; these model the two routes it
# was built for, as Sentry showed them at the 2026-11-12 09:47Z evaluation.


def _probes_at(provider: str, model: str, hours_ago: list[float],
               **kwargs: Any) -> list[ProviderBenchmarkSample]:
    return [_sample(provider, model, minutes_ago=round(hours * 60), **kwargs) for hours in hours_ago]


# QUILL-ROUTER-FZ: failing for over 48h, roughly one probe every four hours,
# the newest almost four hours before the evaluation, an overnight run of
# Cloudflare 403s in the middle of the "model not found" answers.
_LYCEUM_ROUTE = ("lyceum", "moonshotai/kimi-k3.1-pro")
_LYCEUM_HOURS = [3.8, 6.9, 15.2, 18.4, 24.1, 31.5, 34.0, 40.2, 46.7]


def _lyceum_streak() -> list[ProviderBenchmarkSample]:
    provider, model = _LYCEUM_ROUTE
    return [
        *_probes_at(provider, model, _LYCEUM_HOURS[:2], error_status=404),
        *_probes_at(provider, model, _LYCEUM_HOURS[2:5], status="unsupported",
                    error_type="provider_auth_config", error_status=403),
        *_probes_at(provider, model, _LYCEUM_HOURS[5:], error_status=404),
    ]


# QUILL-ROUTER-G7: "Model not available.", one 10.5h gap overnight.
_MAKORA_ROUTE = ("makora", "meta-models/muse-spark-open-816b-a42b-nvfp4")
_MAKORA_HOURS = [4.3, 14.8, 16.1, 18.9, 20.2, 22.7, 24.5, 27.0]


def test_lyceum_kimi_at_production_cadence_is_evidence() -> None:
    sibling = _probes_at("lyceum", "z-ai/glm-5.3", [1.5], status="success")
    found = evaluate_unserved_routes(
        _Store(_lyceum_streak() + sibling),  # type: ignore[arg-type]
        routes=[_LYCEUM_ROUTE, ("lyceum", "z-ai/glm-5.3")], now=NOW,
    )
    assert [(route.provider, route.model) for route in found] == [_LYCEUM_ROUTE]
    assert found[0].samples == len(_LYCEUM_HOURS)
    assert found[0].error_types == ("provider_auth_config", "unsupported_route")


def test_makora_muse_spark_across_an_overnight_gap_is_evidence() -> None:
    samples = _probes_at(*_MAKORA_ROUTE, _MAKORA_HOURS, error_status=404) + _probes_at(
        "makora", "z-ai/glm-5.3", [0.7, 2.9], status="success",
    )
    routes = [_MAKORA_ROUTE, ("makora", "z-ai/glm-5.3")]
    assert _evaluate(samples, routes) == [_MAKORA_ROUTE]


def test_production_cadence_still_needs_a_fresh_sibling_success() -> None:
    routes = [_LYCEUM_ROUTE, ("lyceum", "z-ai/glm-5.3")]
    assert _evaluate(_lyceum_streak(), routes) == []
    # Last sibling success before the window: the monitors may have stopped,
    # or the provider broke for every model.
    stale = _probes_at("lyceum", "z-ai/glm-5.3", [6.5], status="success")
    assert _evaluate(_lyceum_streak() + stale, routes) == []


def test_production_cadence_transient_head_still_breaks_the_streak() -> None:
    routes = [_LYCEUM_ROUTE, ("lyceum", "z-ai/glm-5.3")]
    sibling = _probes_at("lyceum", "z-ai/glm-5.3", [1.5], status="success")
    for error_type, error_status in (("ReadTimeout", None), ("upstream_error", 503),
                                     ("probe_config_error", 400)):
        head = _probes_at(*_LYCEUM_ROUTE, [2.0], status="error", error_type=error_type,
                          error_status=error_status)
        assert _evaluate(_lyceum_streak() + head + sibling, routes) == []
    recovered = _probes_at(*_LYCEUM_ROUTE, [2.0], status="success")
    assert _evaluate(_lyceum_streak() + recovered + sibling, routes) == []


def test_a_gap_longer_than_the_bound_still_splits_episodes() -> None:
    gap_hours = route_health.UNSERVED_MAX_PROBE_GAP.total_seconds() / 3600 + 0.5
    hours = [1.0, 1.0 + gap_hours, *(1.0 + gap_hours + 2.5 * i for i in range(1, 7))]
    samples = _probes_at("phala", "z-ai/glm-5.1", hours) + [_sibling_success()]
    assert _evaluate(samples) == []


def test_gap_bound_sits_between_routine_cadence_and_the_hold() -> None:
    # Longer than the routine gap between two picks of one route (10.5h seen
    # on makora), shorter than a hold, during which the route is not probed.
    gap = route_health.UNSERVED_MAX_PROBE_GAP
    assert dt.timedelta(hours=12) <= gap <= dt.timedelta(hours=holds.HOLD_HOURS) - dt.timedelta(hours=6)
    assert route_health.UNSERVED_MAX_AGE < dt.timedelta(hours=holds.HOLD_HOURS)


# --- public endpoint --------------------------------------------------------


def test_endpoint_publishes_evidence(client, monkeypatch) -> None:
    from trusted_router.storage import InMemoryStore

    now = dt.datetime.now(dt.UTC)
    offset = now - NOW
    samples = [
        dataclasses.replace(
            sample,
            created_at=(dt.datetime.fromisoformat(sample.created_at.replace("Z", "+00:00")) + offset)
            .isoformat().replace("+00:00", "Z"),
        )
        for sample in _streak("phala", "z-ai/glm-5.1") + [_sibling_success()]
    ]
    monkeypatch.setattr(route_health, "rotation_candidates",
                        lambda: {"phala": ["z-ai/glm-5.1", "other/model"]})
    monkeypatch.setattr(InMemoryStore, "provider_route_benchmark_samples",
                        lambda self, **kwargs: _Store(samples).provider_route_benchmark_samples(**kwargs),
                        raising=False)
    response = client.get("/route-health/unserved.json")
    assert response.status_code == 200
    body = response.json()
    assert body["version"] == 1
    assert [(row["provider"], row["model"]) for row in body["routes"]] == [("phala", "z-ai/glm-5.1")]
    assert "error_message" not in json.dumps(body)
    assert holds.parse_evidence(body, now=now) == {("phala", "z-ai/glm-5.1")}
    # The refresh's lift rule reads each route's newest failure from here.
    newest = max(dt.datetime.fromisoformat(s.created_at.replace("Z", "+00:00"))
                 for s in samples if s.model == "z-ai/glm-5.1")
    assert holds.evidence_last_failures(body) == {("phala", "z-ai/glm-5.1"): newest.replace(microsecond=0)}


def test_endpoint_answers_503_when_analytics_is_unavailable(client, monkeypatch) -> None:
    from trusted_router.storage import InMemoryStore

    def unavailable(self, **kwargs):
        raise RuntimeError("operational analytics unavailable")

    monkeypatch.setattr(route_health, "rotation_candidates", lambda: {"phala": ["z-ai/glm-5.1"]})
    monkeypatch.setattr(InMemoryStore, "provider_route_benchmark_samples", unavailable, raising=False)
    response = client.get("/route-health/unserved.json")
    assert response.status_code == 503
    assert "routes" not in response.json()


# --- refresh hold -----------------------------------------------------------


def _row(model_id: str, **extra: Any) -> dict[str, Any]:
    return {
        "id": model_id, "model_type": "chat", "endpoints": ["chat/completions"],
        "input_token_price_per_m": 1_000_000, "output_token_price_per_m": 2_000_000, **extra,
    }


def _manifest(tmp_path: Path, provider: str, rows: list[dict[str, Any]]) -> Path:
    path = tmp_path / f"{provider}.json"
    path.write_text(json.dumps({"provider": provider, "generated_at": "2026-11-11T17:00:00Z",
                                "models": rows}, indent=2) + "\n")
    return path


def _rows(path: Path) -> dict[str, dict[str, Any]]:
    return {row["id"]: row for row in json.loads(path.read_text())["models"]}


def _payload(routes: list[tuple[str, str]], *, generated: dt.datetime = NOW) -> dict[str, Any]:
    return {
        "version": 1,
        "generated_at": generated.isoformat().replace("+00:00", "Z"),
        "routes": [{"provider": provider, "model": model} for provider, model in routes],
    }


def test_listed_but_unserved_route_is_held_after_the_threshold(tmp_path: Path) -> None:
    phala = _manifest(tmp_path, "phala", [_row("z-ai/glm-5.1"), _row("z-ai/glm-5.2"), _row("qwen/qwen3")])
    makora = _manifest(tmp_path, "makora", [_row("meta-models/muse"), _row("z-ai/glm-5.2")])
    makora_before = makora.read_bytes()
    evidence = holds.parse_evidence(_payload([("phala", "z-ai/glm-5.1")]), now=NOW)

    notes = holds.apply_unserved_route_holds(evidence, manifest_dir=tmp_path, now=NOW)

    rows = _rows(phala)
    assert rows["z-ai/glm-5.1"]["routable"] is False
    assert rows["z-ai/glm-5.1"]["routable_reason"] == UNSERVED_ROUTE_HOLD_REASON
    assert rows["z-ai/glm-5.1"][holds.HELD_AT_FIELD] == "2026-11-11T18:00:00Z"
    # Scoped to the exact provider route: siblings and other providers untouched.
    assert "routable" not in rows["z-ai/glm-5.2"] and "routable" not in rows["qwen/qwen3"]
    assert makora.read_bytes() == makora_before
    assert any("held z-ai/glm-5.1" in note for note in notes)


def test_release_tests_recognise_this_hold_and_no_other(tmp_path: Path) -> None:
    # A release test that expects a committed row to route accepts, in its
    # place, tests/provider_holds.row_on_unserved_route_hold. That must be the
    # hold this step writes and nothing else that leaves a row unroutable.
    stamp = {holds.HELD_AT_FIELD: "2026-11-11T17:00:00Z"}
    other_reasons = [
        "provider-canary-failed", "delisted-upstream", "awaiting-price", "price-unavailable",
        "provider-access-unavailable", "operator-hold",
    ]
    others = [
        *[_row(f"vendor/{reason}", routable=False, routable_reason=reason) for reason in other_reasons],
        _row("vendor/curated", routable=False),
        # This step's reason without its stamp, and a lifted hold's record.
        _row("vendor/unstamped", routable=False, routable_reason=UNSERVED_ROUTE_HOLD_REASON),
        _row("vendor/lifted", **{holds.HOLD_COUNT_FIELD: 1, holds.LIFTED_AT_FIELD: "2026-11-11T12:00:00Z"}),
    ]
    # Not this hold either: its stamp on a row that is unroutable for another
    # reason, and its reason and stamp on a row that routes.
    never_written = [
        *[_row(f"vendor/{reason}", routable=False, routable_reason=reason, **stamp) for reason in other_reasons],
        _row("vendor/curated", routable=False, **stamp),
        _row("vendor/routes", routable=True, routable_reason=UNSERVED_ROUTE_HOLD_REASON, **stamp),
        # A row with no "routable" key routes.
        _row("vendor/routes-by-default", routable_reason=UNSERVED_ROUTE_HOLD_REASON, **stamp),
    ]
    assert not any(row_on_unserved_route_hold(row) for row in (*others, *never_written))
    phala = _manifest(tmp_path, "phala", [_row("z-ai/glm-5.1"), _row("z-ai/glm-5.2"), *others])

    holds.apply_unserved_route_holds({("phala", "z-ai/glm-5.1")}, manifest_dir=tmp_path, now=NOW)

    rows = _rows(phala)
    assert {model for model, row in rows.items() if row_on_unserved_route_hold(row)} == {"z-ai/glm-5.1"}
    # Once the step lifts it, the row is expected to route again.
    holds.apply_unserved_route_holds(set(), manifest_dir=tmp_path, now=NOW + dt.timedelta(hours=25))
    lifted = _rows(phala)["z-ai/glm-5.1"]
    assert lifted.get("routable") is not False and not row_on_unserved_route_hold(lifted)


def test_hold_survives_the_next_refresh_until_it_expires(tmp_path: Path) -> None:
    held = _row("z-ai/glm-5.1", routable=False, routable_reason=UNSERVED_ROUTE_HOLD_REASON,
                **{holds.HELD_AT_FIELD: "2026-11-11T06:00:00Z"})
    phala = _manifest(tmp_path, "phala", [held, _row("z-ai/glm-5.2"), _row("qwen/qwen3")])
    before = phala.read_bytes()
    # Held routes are not probed, so they drop out of the evidence; the hold stays.
    holds.apply_unserved_route_holds(set(), manifest_dir=tmp_path, now=NOW)
    assert phala.read_bytes() == before


def test_recovered_route_is_lifted_when_the_hold_expires(tmp_path: Path) -> None:
    held = _row("z-ai/glm-5.1", routable=False, routable_reason=UNSERVED_ROUTE_HOLD_REASON,
                **{holds.HELD_AT_FIELD: "2026-11-10T17:00:00Z"})
    other = _row("z-ai/glm-5.0", routable=False, routable_reason="provider-access-unavailable")
    phala = _manifest(tmp_path, "phala", [held, other, _row("z-ai/glm-5.2"), _row("qwen/qwen3")])

    notes = holds.apply_unserved_route_holds(set(), manifest_dir=tmp_path, now=NOW)

    rows = _rows(phala)
    # Routable again, explicitly: an absent key would leave the row ambiguous.
    assert rows["z-ai/glm-5.1"]["routable"] is True
    assert {"routable_reason", holds.HELD_AT_FIELD}.isdisjoint(rows["z-ai/glm-5.1"])
    # Other hold reasons are never this step's to lift.
    assert rows["z-ai/glm-5.0"]["routable_reason"] == "provider-access-unavailable"
    assert any("lifted expired" in note for note in notes)


@pytest.mark.parametrize("before", [{"routable": True}, {}], ids=["explicit-true", "absent"])
def test_a_lift_restores_the_routability_the_hold_recorded(tmp_path: Path, before: dict[str, Any]) -> None:
    phala = _manifest(tmp_path, "phala", [
        _row("z-ai/glm-5.1", **before), _row("z-ai/glm-5.2"), _row("qwen/qwen3"),
    ])
    holds.apply_unserved_route_holds({("phala", "z-ai/glm-5.1")}, manifest_dir=tmp_path, now=NOW)
    held = _rows(phala)["z-ai/glm-5.1"]
    assert (held["routable"], held[UNSERVED_ROUTE_PRIOR_ROUTABLE_FIELD]) == (False, True)
    assert UNSERVED_ROUTE_PRIOR_REASON_FIELD not in held

    holds.apply_unserved_route_holds(set(), manifest_dir=tmp_path, now=NOW + dt.timedelta(hours=25))

    lifted = _rows(phala)["z-ai/glm-5.1"]
    # Routable again with an explicit value, and the record is gone.
    assert lifted["routable"] is True
    assert {"routable_reason", holds.HELD_AT_FIELD, UNSERVED_ROUTE_PRIOR_ROUTABLE_FIELD,
            UNSERVED_ROUTE_PRIOR_REASON_FIELD}.isdisjoint(lifted)


@pytest.mark.parametrize("prior_reason", ["provider-access-unavailable", None])
def test_a_lift_never_makes_routable_a_row_that_was_not_routable_before_the_hold(
    tmp_path: Path, prior_reason: str | None,
) -> None:
    # The planner only holds routable rows, but a hold placed by hand (or by a
    # future caller) on an unroutable row must not lift it into a route.
    row = _row("z-ai/glm-5.1", routable=False, routable_reason="provider-access-unavailable")
    if prior_reason is None:
        row.pop("routable_reason")
    holds.record_routability_before_hold(row)
    row.update(routable=False, routable_reason=UNSERVED_ROUTE_HOLD_REASON,
               **{holds.HELD_AT_FIELD: "2026-11-10T17:00:00Z", holds.HOLD_COUNT_FIELD: 1})
    phala = _manifest(tmp_path, "phala", [row, _row("z-ai/glm-5.2"), _row("qwen/qwen3")])

    notes = holds.apply_unserved_route_holds(set(), manifest_dir=tmp_path, now=NOW)

    lifted = _rows(phala)["z-ai/glm-5.1"]
    assert any("lifted expired" in note for note in notes)
    assert lifted["routable"] is False
    assert lifted.get("routable_reason") == prior_reason
    assert {holds.HELD_AT_FIELD, UNSERVED_ROUTE_PRIOR_ROUTABLE_FIELD,
            UNSERVED_ROUTE_PRIOR_REASON_FIELD}.isdisjoint(lifted)


def test_a_replaced_holds_routability_record_is_cleared(tmp_path: Path) -> None:
    # A failed canary replaces an unserved hold; the record is meaningful only
    # under the unserved hold, so the next pass drops it.
    row = _row("z-ai/glm-5.1", routable=False, routable_reason="provider-canary-failed",
               **{UNSERVED_ROUTE_PRIOR_ROUTABLE_FIELD: True})
    phala = _manifest(tmp_path, "phala", [row, _row("z-ai/glm-5.2"), _row("qwen/qwen3")])
    holds.apply_unserved_route_holds(set(), manifest_dir=tmp_path, now=NOW)
    after = _rows(phala)["z-ai/glm-5.1"]
    assert (after["routable"], after["routable_reason"]) == (False, "provider-canary-failed")
    assert UNSERVED_ROUTE_PRIOR_ROUTABLE_FIELD not in after


def test_a_route_still_unserved_at_expiry_is_held_again(tmp_path: Path) -> None:
    held = _row("z-ai/glm-5.1", routable=False, routable_reason=UNSERVED_ROUTE_HOLD_REASON,
                **{holds.HELD_AT_FIELD: "2026-11-10T17:00:00Z"})
    phala = _manifest(tmp_path, "phala", [held, _row("z-ai/glm-5.2"), _row("qwen/qwen3")])
    holds.apply_unserved_route_holds({("phala", "z-ai/glm-5.1")}, manifest_dir=tmp_path, now=NOW)
    row = _rows(phala)["z-ai/glm-5.1"]
    assert (row["routable"], row["routable_reason"], row[holds.HELD_AT_FIELD]) == (
        False, UNSERVED_ROUTE_HOLD_REASON, "2026-11-11T18:00:00Z",
    )


def test_analytics_unavailable_preserves_unexpired_holds(tmp_path: Path, monkeypatch, capsys) -> None:
    class FrozenDatetime(dt.datetime):
        @classmethod
        def now(cls, tz: dt.tzinfo | None = None) -> dt.datetime:
            return NOW.astimezone(tz) if tz is not None else NOW.replace(tzinfo=None)

    # The CLI uses wall time; keep the six-hour hold unexpired on every run.
    monkeypatch.setattr(holds, "datetime", FrozenDatetime)
    held = _row("z-ai/glm-5.1", routable=False, routable_reason=UNSERVED_ROUTE_HOLD_REASON,
                **{holds.HELD_AT_FIELD: "2026-11-11T12:00:00Z"})
    phala = _manifest(tmp_path, "phala", [held, _row("z-ai/glm-5.2"), _row("qwen/qwen3")])
    makora = _manifest(tmp_path, "makora", [_row("meta-models/muse"), _row("z-ai/glm-5.2")])
    before = {path: path.read_bytes() for path in (phala, makora)}

    def unavailable(source: str) -> set[tuple[str, str]]:
        raise RuntimeError("503 route health unavailable")

    monkeypatch.setattr(holds, "fetch_evidence", unavailable)
    assert holds.main(["--manifest-dir", str(tmp_path)]) == 0
    assert {path: path.read_bytes() for path in before} == before
    assert "holding nothing" in capsys.readouterr().out


@pytest.mark.parametrize("payload", [
    _payload([("phala", "z-ai/glm-5.1")], generated=NOW - dt.timedelta(hours=3)),
    _payload([("phala", "z-ai/glm-5.1")], generated=NOW + dt.timedelta(minutes=10)),
    {"version": 2, "generated_at": "2026-11-11T18:00:00Z", "routes": []},
    {"version": 1, "generated_at": "2026-11-11T18:00:00Z", "routes": [{"provider": "phala"}]},
    {"version": 1, "generated_at": "2026-11-11T18:00:00Z"},
    {"error": "route health unavailable"},
])
def test_stale_or_malformed_evidence_is_rejected(payload: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        holds.parse_evidence(payload, now=NOW)


def test_a_provider_is_never_held_wholesale(tmp_path: Path) -> None:
    single = _manifest(tmp_path, "lonely", [_row("only/model")])
    pair = _manifest(tmp_path, "pair", [_row("a/one"), _row("b/two"), _row("c/held", routable=False,
                                                                             routable_reason="price-unavailable")])
    before = {path: path.read_bytes() for path in (single, pair)}
    notes = holds.apply_unserved_route_holds(
        {("lonely", "only/model"), ("pair", "a/one"), ("pair", "b/two")}, manifest_dir=tmp_path, now=NOW,
    )
    assert {path: path.read_bytes() for path in before} == before
    assert sum("provider-wide problem" in note for note in notes) == 2


def test_the_provider_cap_cannot_ratchet_across_runs(tmp_path: Path) -> None:
    held = [_row(f"m/{i}", routable=False, routable_reason=UNSERVED_ROUTE_HOLD_REASON,
                 **{holds.HELD_AT_FIELD: "2026-11-11T12:00:00Z"}) for i in range(5)]
    path = _manifest(tmp_path, "wide", held + [_row(f"m/{i}") for i in range(5, 10)])
    before = path.read_bytes()
    # Five held of ten already; one more would make a majority.
    notes = holds.apply_unserved_route_holds({("wide", "m/5")}, manifest_dir=tmp_path, now=NOW)
    assert path.read_bytes() == before
    assert any("6 of 10 routes unserved" in note for note in notes)


def test_lift_never_publishes_an_unpriced_or_delisted_row(tmp_path: Path) -> None:
    expired = {"routable": False, "routable_reason": UNSERVED_ROUTE_HOLD_REASON,
               holds.HELD_AT_FIELD: "2026-11-10T12:00:00Z"}
    unpriced = {"id": "z-ai/unpriced", "model_type": "chat", "endpoints": ["chat/completions"], **expired}
    delisted = _row("z-ai/gone", missing_since="2026-11-11", **expired)
    path = _manifest(tmp_path, "phala", [unpriced, delisted, _row("z-ai/glm-5.2"), _row("qwen/qwen3")])
    holds.apply_unserved_route_holds(None, manifest_dir=tmp_path, now=NOW)
    rows = _rows(path)
    assert (rows["z-ai/unpriced"]["routable"], rows["z-ai/unpriced"]["routable_reason"]) == (False, "price-unavailable")
    assert (rows["z-ai/gone"]["routable"], rows["z-ai/gone"]["routable_reason"]) == (False, "delisted-upstream")
    assert holds.HELD_AT_FIELD not in rows["z-ai/unpriced"] and holds.HELD_AT_FIELD not in rows["z-ai/gone"]


def test_evidence_built_just_after_the_runner_clock_is_accepted() -> None:
    payload = _payload([("phala", "z-ai/glm-5.1")], generated=NOW + dt.timedelta(seconds=40))
    assert holds.parse_evidence(payload, now=NOW) == {("phala", "z-ai/glm-5.1")}


def test_more_than_the_route_cap_holds_nothing(tmp_path: Path) -> None:
    rows = [_row(f"m/{i}") for i in range(100)]
    path = _manifest(tmp_path, "wide", rows)
    before = path.read_bytes()
    evidence = {("wide", f"m/{i}") for i in range(holds.MAX_ROUTES + 1)}
    notes = holds.apply_unserved_route_holds(evidence, manifest_dir=tmp_path, now=NOW)
    assert path.read_bytes() == before
    assert any("cap" in note for note in notes)


def test_routes_without_a_manifest_row_are_reported_not_invented(tmp_path: Path) -> None:
    path = _manifest(tmp_path, "phala", [_row("z-ai/glm-5.2"), _row("qwen/qwen3")])
    before = path.read_bytes()
    notes = holds.apply_unserved_route_holds(
        {("phala", "z-ai/glm-9"), ("ghost", "x/y")}, manifest_dir=tmp_path, now=NOW,
    )
    assert path.read_bytes() == before
    assert any("ghost: no provider manifest" in note for note in notes)
    assert any("z-ai/glm-9 is not a routable manifest row" in note for note in notes)


def test_hold_reason_is_a_valid_fail_closed_quarantine() -> None:
    raw = {
        "generated_at": "2026-11-11T17:00:00Z",
        "models": [_row("a/one", routable=False, routable_reason=UNSERVED_ROUTE_HOLD_REASON)],
    }
    deadline = provider_manifest_canary_quarantine_valid_until("lyceum", raw)
    assert deadline is not None and deadline > NOW


def test_shared_writer_carries_the_hold_through_discovery(tmp_path: Path) -> None:
    from scripts.pricing.base import ModelPrice, ProviderPricingResult
    from scripts.pricing.manifest import write_discovered_chat_manifest

    held = _row("z-ai/glm-5.1", routable=False, routable_reason=UNSERVED_ROUTE_HOLD_REASON,
                **{holds.HELD_AT_FIELD: "2026-11-11T12:00:00Z"})
    path = _manifest(tmp_path, "phala", [held, _row("z-ai/glm-5.2"), _row("qwen/qwen3")])
    prices = {model: ModelPrice(1_000_000, 2_000_000) for model in ("z-ai/glm-5.1", "z-ai/glm-5.2", "qwen/qwen3")}
    write_discovered_chat_manifest(
        ProviderPricingResult(slug="phala", prices=prices, source="api", fetched_url="https://example.test"),
        manifest_path=path,
        # The provider still lists the model, even claims it routable.
        discovered_rows={model: {"id": model, "upstream_id": model, "routable": True} for model in prices},
        source_url="https://example.test",
    )
    row = _rows(path)["z-ai/glm-5.1"]
    assert (row["routable"], row["routable_reason"]) == (False, UNSERVED_ROUTE_HOLD_REASON)
    assert row[holds.HELD_AT_FIELD] == "2026-11-11T12:00:00Z"


def test_a_non_probe_sibling_success_is_not_sibling_proof() -> None:
    samples = _streak("phala", "z-ai/glm-5.1") + [
        _sample("phala", "other/model", minutes_ago=20, status="success", source="live"),
    ]
    assert _evaluate(samples) == []


def test_lift_judges_the_price_as_the_row_would_be_published(tmp_path: Path) -> None:
    # A decision row with an image price is valid only while not routable;
    # lifting it must not publish it routable on the strength of the hold.
    decision = {
        "id": "decisionmodelsio/jev", "model_type": "decision", "endpoints": ["decide"],
        "input_token_price_per_m": 1_000_000, "output_token_price_per_m": 0,
        "decision_image_input_price_per_m": 2_000_000,
        "routable": False, "routable_reason": UNSERVED_ROUTE_HOLD_REASON,
        holds.HELD_AT_FIELD: "2026-11-10T12:00:00Z",
    }
    from trusted_router.provider_manifest_policy import provider_manifest_row_price_is_valid
    assert provider_manifest_row_price_is_valid(decision)  # passes only because it is held
    path = _manifest(tmp_path, "decisionmodelsio", [decision, _row("a/one"), _row("b/two")])
    holds.apply_unserved_route_holds(None, manifest_dir=tmp_path, now=NOW)
    row = _rows(path)["decisionmodelsio/jev"]
    assert (row["routable"], row["routable_reason"]) == (False, "price-unavailable")


def test_lift_sets_unroutable_explicitly_on_delisted_or_unpriced_rows(tmp_path: Path) -> None:
    # A hand-edited hold missing routable=false must still lift fail-closed.
    base = {"routable_reason": UNSERVED_ROUTE_HOLD_REASON, holds.HELD_AT_FIELD: "2026-11-10T12:00:00Z"}
    unpriced = {"id": "z-ai/unpriced", "model_type": "chat", "endpoints": ["chat/completions"], **base}
    delisted = _row("z-ai/gone", missing_since="2026-11-11", **base)
    path = _manifest(tmp_path, "phala", [unpriced, delisted, _row("z-ai/glm-5.2"), _row("qwen/qwen3")])
    holds.apply_unserved_route_holds(None, manifest_dir=tmp_path, now=NOW)
    rows = _rows(path)
    assert (rows["z-ai/unpriced"]["routable"], rows["z-ai/unpriced"]["routable_reason"]) == (False, "price-unavailable")
    assert (rows["z-ai/gone"]["routable"], rows["z-ai/gone"]["routable_reason"]) == (False, "delisted-upstream")


def test_a_future_dated_hold_stamp_is_lifted_not_kept_forever(tmp_path: Path) -> None:
    held = _row("z-ai/glm-5.1", routable=False, routable_reason=UNSERVED_ROUTE_HOLD_REASON,
                **{holds.HELD_AT_FIELD: "2099-01-01T00:00:00Z"})
    path = _manifest(tmp_path, "phala", [held, _row("z-ai/glm-5.2"), _row("qwen/qwen3")])
    holds.apply_unserved_route_holds(set(), manifest_dir=tmp_path, now=NOW)
    lifted = _rows(path)["z-ai/glm-5.1"]
    assert lifted["routable"] is True
    assert {"routable_reason", holds.HELD_AT_FIELD}.isdisjoint(lifted)


def test_the_route_cap_counts_holds_already_in_place(tmp_path: Path) -> None:
    # Held routes leave the probe rotation and the evidence, so a per-run cap
    # alone would let a rolling problem accumulate holds hour after hour.
    stamp = {holds.HELD_AT_FIELD: "2026-11-11T12:00:00Z"}
    for index in range(holds.MAX_ROUTES):
        _manifest(tmp_path, f"p{index}", [
            _row("m/held", routable=False, routable_reason=UNSERVED_ROUTE_HOLD_REASON, **stamp),
            _row("m/a"), _row("m/b"), _row("m/c"),
        ])
    fresh = _manifest(tmp_path, "fresh", [_row("m/a"), _row("m/b"), _row("m/c")])
    before = fresh.read_bytes()
    notes = holds.apply_unserved_route_holds({("fresh", "m/a")}, manifest_dir=tmp_path, now=NOW)
    assert fresh.read_bytes() == before
    assert any("holding nothing new" in note for note in notes)
    # Below the total cap the same evidence holds.
    (tmp_path / "p0.json").unlink()
    holds.apply_unserved_route_holds({("fresh", "m/a")}, manifest_dir=tmp_path, now=NOW)
    assert _rows(fresh)["m/a"]["routable_reason"] == UNSERVED_ROUTE_HOLD_REASON


def _unserved(model: str) -> dict[str, Any]:
    return _row(model, routable=False, routable_reason=UNSERVED_ROUTE_HOLD_REASON,
                **{holds.HELD_AT_FIELD: "2026-11-11T12:00:00Z"})


def test_a_failed_model_canary_replaces_an_unserved_hold(tmp_path: Path) -> None:
    # Databricks kimi-k3, 2026-11-14: the refresh held it as unserved, then an
    # authenticated canary of the model failed. The canary's hold must win:
    # left alone, the timed hold expires and publishes a route whose newest
    # canary failed.
    from scripts.pricing.manifest import set_manifest_model_canary_states

    path = _manifest(tmp_path, "phala", [_unserved("z-ai/glm-5.1"), _row("z-ai/glm-5.2"), _row("qwen/qwen3")])
    set_manifest_model_canary_states(path, checked_model_ids={"z-ai/glm-5.1", "z-ai/glm-5.2"},
                                     healthy_model_ids={"z-ai/glm-5.2"})
    row = _rows(path)["z-ai/glm-5.1"]
    assert (row["routable"], row["routable_reason"]) == (False, "provider-canary-failed")
    assert holds.HELD_AT_FIELD not in row

    # Long after the unserved hold would have expired, the expiry step leaves
    # the canary's hold in place; only a passing canary lifts it.
    later = NOW + dt.timedelta(hours=holds.HOLD_HOURS * 3)
    holds.apply_unserved_route_holds(set(), manifest_dir=tmp_path, now=later)
    assert _rows(path)["z-ai/glm-5.1"]["routable_reason"] == "provider-canary-failed"
    set_manifest_model_canary_states(path, checked_model_ids={"z-ai/glm-5.1"}, healthy_model_ids={"z-ai/glm-5.1"})
    assert {"routable", "routable_reason"}.isdisjoint(_rows(path)["z-ai/glm-5.1"])


def test_a_passing_model_canary_leaves_an_unserved_hold_to_expire(tmp_path: Path) -> None:
    from scripts.pricing.manifest import set_manifest_model_canary_states

    path = _manifest(tmp_path, "phala", [_unserved("z-ai/glm-5.1"), _row("z-ai/glm-5.2")])
    before = path.read_bytes()
    set_manifest_model_canary_states(path, checked_model_ids={"z-ai/glm-5.1"}, healthy_model_ids={"z-ai/glm-5.1"})
    assert json.loads(path.read_bytes()) == json.loads(before)


def test_a_failed_model_canary_still_leaves_operator_holds_alone(tmp_path: Path) -> None:
    # Negative control: only the unserved-route hold yields to the canary.
    from scripts.pricing.manifest import set_manifest_model_canary_states

    operator = _row("z-ai/glm-5.0", routable=False, routable_reason="provider-access-unavailable")
    path = _manifest(tmp_path, "phala", [operator, _unserved("z-ai/glm-5.1"), _row("z-ai/glm-5.2")])
    set_manifest_model_canary_states(path, checked_model_ids={"z-ai/glm-5.0", "z-ai/glm-5.1"},
                                     healthy_model_ids=set())
    rows = _rows(path)
    assert rows["z-ai/glm-5.0"]["routable_reason"] == "provider-access-unavailable"
    assert rows["z-ai/glm-5.1"]["routable_reason"] == "provider-canary-failed"
    # Unchecked rows are untouched.
    assert "routable" not in rows["z-ai/glm-5.2"]


def test_a_provider_wide_canary_failure_leaves_an_unserved_hold(tmp_path: Path) -> None:
    # A provider-wide canary proves nothing about one model, and its hold
    # lifts on the next provider-wide pass: replacing the unserved hold with
    # it could publish the route before the unserved hold expires.
    from scripts.pricing.manifest import set_manifest_canary_state

    path = _manifest(tmp_path, "phala", [_unserved("z-ai/glm-5.1"), _row("z-ai/glm-5.2")])
    set_manifest_canary_state(path, healthy=False)
    rows = _rows(path)
    assert rows["z-ai/glm-5.1"]["routable_reason"] == UNSERVED_ROUTE_HOLD_REASON
    assert rows["z-ai/glm-5.1"][holds.HELD_AT_FIELD] == "2026-11-11T12:00:00Z"
    assert rows["z-ai/glm-5.2"]["routable_reason"] == "provider-canary-failed"


def test_unserved_evidence_never_overwrites_an_existing_canary_hold(tmp_path: Path) -> None:
    canary = _row("z-ai/glm-5.1", routable=False, routable_reason="provider-canary-failed")
    path = _manifest(tmp_path, "phala", [canary, _row("z-ai/glm-5.2"), _row("qwen/qwen3"), _row("m/a")])
    before = path.read_bytes()
    notes = holds.apply_unserved_route_holds({("phala", "z-ai/glm-5.1")}, manifest_dir=tmp_path, now=NOW)
    assert path.read_bytes() == before
    assert any("z-ai/glm-5.1 is not a routable manifest row; not held" in note for note in notes)


def test_a_quarantined_providers_manifest_is_left_exactly_as_published(tmp_path: Path) -> None:
    # A quarantine keeps the provider's committed manifest byte for byte
    # (scripts/pricing/quarantine.py): no lift of an expired hold, no new hold.
    held = _row("z-ai/glm-5.1", routable=False, routable_reason=UNSERVED_ROUTE_HOLD_REASON,
                **{holds.HELD_AT_FIELD: "2026-11-10T17:00:00Z"})
    phala = _manifest(tmp_path, "phala", [held, _row("z-ai/glm-5.2"), _row("qwen/qwen3")])
    before = phala.read_bytes()
    evidence = holds.parse_evidence(_payload([("phala", "z-ai/glm-5.2")]), now=NOW)

    notes = holds.apply_unserved_route_holds(evidence, manifest_dir=tmp_path, now=NOW,
                                             frozen=frozenset({"phala"}))

    assert phala.read_bytes() == before
    assert "phala: quarantined; manifest left as published" in notes


def test_quarantined_manifests_come_from_the_runs_quarantine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from scripts.pricing import quarantine

    state = tmp_path / "q.json"
    until = dt.datetime.now(dt.UTC) + dt.timedelta(hours=1)
    quarantine.dump_state(state, [quarantine.Entry("phala", "r", until), quarantine.Entry("no_such_module", "r", until)])
    monkeypatch.setenv("TR_PRICE_QUARANTINE", str(state))
    assert holds.quarantined_manifests() == frozenset({"phala", "no_such_module"})
    monkeypatch.delenv("TR_PRICE_QUARANTINE")
    assert holds.quarantined_manifests() == frozenset()


def test_a_quarantined_manifests_holds_still_count_against_the_route_cap(tmp_path: Path) -> None:
    held = [_row(f"m/{i}", routable=False, routable_reason=UNSERVED_ROUTE_HOLD_REASON,
                 **{holds.HELD_AT_FIELD: "2026-11-11T06:00:00Z"}) for i in range(holds.MAX_ROUTES)]
    _manifest(tmp_path, "phala", held)
    other = _manifest(tmp_path, "makora", [_row(f"x/{i}") for i in range(10)])
    before = other.read_bytes()
    evidence = holds.parse_evidence(_payload([("makora", "x/1")]), now=NOW)
    notes = holds.apply_unserved_route_holds(evidence, manifest_dir=tmp_path, now=NOW,
                                             frozen=frozenset({"phala"}))
    assert other.read_bytes() == before
    assert any("route cap; holding nothing new" in note for note in notes)


def _lifted_row(model_id: str, lifted_at: str) -> dict[str, Any]:
    return _row(model_id, routable=True, **{holds.HOLD_COUNT_FIELD: 1, holds.LIFTED_AT_FIELD: lifted_at})


def _with_failures(routes: list[tuple[str, str, str | None]]) -> dict[str, Any]:
    payload = _payload([(provider, model) for provider, model, _ in routes])
    for row, (_, _, last) in zip(payload["routes"], routes, strict=True):
        if last is not None:
            row["last_failure_at"] = last
    return payload


def _apply(tmp_path: Path, payload: dict[str, Any]) -> list[str]:
    return holds.apply_unserved_route_holds(
        holds.parse_evidence(payload, now=NOW), manifest_dir=tmp_path, now=NOW,
        last_failures=holds.evidence_last_failures(payload),
    )


def test_failures_from_before_a_lift_do_not_hold_the_route_again(tmp_path: Path) -> None:
    # Lifted by hand at 16:00 once the cause was fixed; its newest samples are
    # still the 14:30 failures that placed the hold, which route health keeps
    # publishing until a new probe runs.
    phala = _manifest(tmp_path, "phala", [
        _lifted_row("z-ai/glm-5.1", "2026-11-11T16:00:00Z"), _row("z-ai/glm-5.2"), _row("qwen/qwen3"),
    ])
    notes = _apply(tmp_path, _with_failures([("phala", "z-ai/glm-5.1", "2026-11-11T14:30:00Z")]))
    row = _rows(phala)["z-ai/glm-5.1"]
    assert row["routable"] is True and holds.HELD_AT_FIELD not in row
    assert any("predates its lift" in note for note in notes)


def test_a_failure_after_the_lift_holds_it_again_escalated(tmp_path: Path) -> None:
    phala = _manifest(tmp_path, "phala", [
        _lifted_row("z-ai/glm-5.1", "2026-11-11T16:00:00Z"), _row("z-ai/glm-5.2"), _row("qwen/qwen3"),
    ])
    notes = _apply(tmp_path, _with_failures([("phala", "z-ai/glm-5.1", "2026-11-11T17:10:00Z")]))
    row = _rows(phala)["z-ai/glm-5.1"]
    assert (row["routable"], row["routable_reason"], row[holds.HOLD_COUNT_FIELD]) == (
        False, UNSERVED_ROUTE_HOLD_REASON, 2,
    )
    assert any("repeat hold 2" in note for note in notes)


@pytest.mark.parametrize("last", [None, "not a time"])
def test_evidence_without_a_last_failure_cannot_excuse_a_route(tmp_path: Path, last: str | None) -> None:
    phala = _manifest(tmp_path, "phala", [
        _lifted_row("z-ai/glm-5.1", "2026-11-11T16:00:00Z"), _row("z-ai/glm-5.2"), _row("qwen/qwen3"),
    ])
    _apply(tmp_path, _with_failures([("phala", "z-ai/glm-5.1", last)]))
    assert _rows(phala)["z-ai/glm-5.1"]["routable"] is False


def test_a_future_dated_lift_stamp_excuses_nothing(tmp_path: Path) -> None:
    phala = _manifest(tmp_path, "phala", [
        _lifted_row("z-ai/glm-5.1", "2026-11-12T18:00:00Z"), _row("z-ai/glm-5.2"), _row("qwen/qwen3"),
    ])
    _apply(tmp_path, _with_failures([("phala", "z-ai/glm-5.1", "2026-11-11T17:10:00Z")]))
    assert _rows(phala)["z-ai/glm-5.1"]["routable"] is False


def test_a_never_held_route_is_held_as_before(tmp_path: Path) -> None:
    phala = _manifest(tmp_path, "phala", [_row("z-ai/glm-5.1"), _row("z-ai/glm-5.2"), _row("qwen/qwen3")])
    _apply(tmp_path, _with_failures([("phala", "z-ai/glm-5.1", "2026-11-11T14:30:00Z")]))
    row = _rows(phala)["z-ai/glm-5.1"]
    assert (row["routable"], row[holds.HOLD_COUNT_FIELD]) == (False, 1)


def test_the_cli_reads_last_failures_from_saved_evidence(tmp_path: Path, monkeypatch) -> None:
    class FrozenDatetime(dt.datetime):
        @classmethod
        def now(cls, tz: dt.tzinfo | None = None) -> dt.datetime:
            return NOW.astimezone(tz) if tz is not None else NOW.replace(tzinfo=None)

    monkeypatch.setattr(holds, "datetime", FrozenDatetime)
    (tmp_path / "m").mkdir()
    phala = _manifest(tmp_path / "m", "phala", [
        _lifted_row("z-ai/glm-5.1", "2026-11-11T16:00:00Z"), _row("z-ai/glm-5.2"), _row("qwen/qwen3"),
    ])
    saved = tmp_path / "evidence.json"
    saved.write_text(json.dumps(_with_failures([("phala", "z-ai/glm-5.1", "2026-11-11T14:30:00Z")])))
    assert holds.main(["--manifest-dir", str(tmp_path / "m"), "--json", str(saved)]) == 0
    assert _rows(phala)["z-ai/glm-5.1"]["routable"] is True


def test_a_hand_lifted_ergo_maple_row_survives_its_pre_fix_failures(tmp_path: Path) -> None:
    # 2026-12-04: Ergo's Maple route was held on failures that ended once the
    # gateway trusted Maple's signed front history, then lifted by hand. The
    # same failures, still the route's newest samples, must not re-hold it.
    manifest = json.loads((holds.MANIFEST_DIR / "maple.json").read_text())
    for row in manifest["models"]:
        if row["id"] == "amazon/ergo":
            for field in ("routable_reason", holds.HELD_AT_FIELD, "unserved_prior_routable"):
                row.pop(field, None)
            row.update({"routable": True, holds.HOLD_COUNT_FIELD: 1, holds.LIFTED_AT_FIELD: "2026-12-04T20:21:58Z"})
    (tmp_path / "maple.json").write_text(json.dumps(manifest, indent=2) + "\n")
    now = dt.datetime(2026, 12, 4, 21, 30, tzinfo=dt.UTC)
    payload = _with_failures([("maple", "amazon/ergo", "2026-12-04T18:30:00Z")])
    payload["generated_at"] = "2026-12-04T21:25:00Z"
    notes = holds.apply_unserved_route_holds(
        holds.parse_evidence(payload, now=now), manifest_dir=tmp_path, now=now,
        last_failures=holds.evidence_last_failures(payload),
    )
    assert _rows(tmp_path / "maple.json")["amazon/ergo"]["routable"] is True, notes
    # A failure after the lift would hold it again, for 48 hours.
    payload = _with_failures([("maple", "amazon/ergo", "2026-12-04T21:10:00Z")])
    payload["generated_at"] = "2026-12-04T21:25:00Z"
    holds.apply_unserved_route_holds(
        holds.parse_evidence(payload, now=now), manifest_dir=tmp_path, now=now,
        last_failures=holds.evidence_last_failures(payload),
    )
    row = _rows(tmp_path / "maple.json")["amazon/ergo"]
    assert (row["routable"], row[holds.HOLD_COUNT_FIELD]) == (False, 2)
