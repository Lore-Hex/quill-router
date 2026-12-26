from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from trusted_router.synthetic import route_health

DIGEST_HOUR = datetime(2026, 11, 18, route_health.DEGRADATION_DIGEST_HOUR_UTC, 1, tzinfo=UTC)


def test_expiring_catalog_alerts_are_provider_grouped_and_metadata_only(monkeypatch):
    now = datetime(2026, 9, 11, tzinfo=UTC)
    expired = now - timedelta(hours=1)
    endpoints = {
        "a": SimpleNamespace(provider="near-ai", catalog_valid_until=expired),
        "b": SimpleNamespace(provider="near-ai", catalog_valid_until=expired),
        "c": SimpleNamespace(provider="healthy", catalog_valid_until=now + timedelta(days=10)),
        "d": SimpleNamespace(provider="static", catalog_valid_until=None),
        "e": SimpleNamespace(provider="soon", catalog_valid_until=now + timedelta(hours=24)),
    }
    events = []
    monkeypatch.setattr("trusted_router.synthetic.alerts.ops_alert", lambda message, **kw: events.append((message, kw)))
    assert route_health.report_catalog_freshness(endpoints=endpoints.values(), now=now) == ["near-ai", "soon"]
    assert len(events) == 2
    assert events[0][1]["fingerprint"] == ["catalog-freshness", "near-ai"]
    assert "expired" in events[0][0]
    assert "expires" in events[1][0]


def test_a_row_deadline_alert_names_only_the_expiring_models(monkeypatch):
    # One model's promotion ends: the provider's other routes keep serving, so
    # the alert names those models instead of claiming the provider expires.
    # Same fingerprint, so it resolves the provider's existing issue.
    now = datetime(2026, 11, 11, 13, tzinfo=UTC)
    cutover = datetime(2026, 11, 12, tzinfo=UTC)
    later = now + timedelta(days=14)

    def route(model, deadline, kind="prepaid"):
        return SimpleNamespace(
            provider="decisionmodelsio", model_id=f"decisionmodelsio/{model}",
            id=f"decisionmodelsio/{model}@decisionmodelsio/{kind}", catalog_valid_until=deadline,
        )

    endpoints = [
        route("s1-pro", cutover), route("s1-pro", cutover, "byok"), route("s1-pro-2", cutover),
        route("s1-fast", later), route("s1-pro-3", later),
    ]
    events = []
    monkeypatch.setattr("trusted_router.synthetic.alerts.ops_alert", lambda message, **kw: events.append((message, kw)))
    assert route_health.report_catalog_freshness(endpoints=endpoints, now=now) == ["decisionmodelsio"]
    (message, kw), = events
    assert kw["fingerprint"] == ["catalog-freshness", "decisionmodelsio"]
    assert message.startswith(
        "catalog-freshness: decisionmodelsio models decisionmodelsio/s1-pro, "
        "decisionmodelsio/s1-pro-2 expire within 48 hours; deadline=2026-11-12T00:00:00+00:00."
    )
    assert "Only these models' routes are affected" in message
    assert "verify a current tariff" in message
    assert "restores them" not in message
    assert "s1-fast" not in message and "s1-pro-3" not in message
    events.clear()
    assert route_health.report_catalog_freshness(endpoints=endpoints, now=cutover) == ["decisionmodelsio"]
    assert " expired; " in events[0][0] and "s1-pro-2" in events[0][0]
    # Once the provider's own deadline is near too, the alert is provider-wide.
    events.clear()
    route_health.report_catalog_freshness(endpoints=endpoints, now=later - timedelta(hours=1))
    assert events[0][0].startswith("catalog-freshness: decisionmodelsio expired;")
    assert "Repair discovery" in events[0][0]


def test_routes_without_a_deadline_keep_the_provider_serving(monkeypatch):
    # A provider that does not expire as a whole (its ordinary routes carry no
    # deadline) is never reported as expiring because of a few dated rows.
    now = datetime(2026, 12, 9, 16, tzinfo=UTC)
    promo_end = now + timedelta(hours=20)

    def route(model, deadline):
        return SimpleNamespace(provider="promo-host", model_id=model, catalog_valid_until=deadline)

    endpoints = [route("promo/a", promo_end), route("promo/b", promo_end), route("chat/x", None), route("chat/y", None)]
    events = []
    monkeypatch.setattr("trusted_router.synthetic.alerts.ops_alert", lambda message, **kw: events.append((message, kw)))
    assert route_health.report_catalog_freshness(endpoints=endpoints, now=now) == ["promo-host"]
    (message, kw), = events
    assert message.startswith("catalog-freshness: promo-host models promo/a, promo/b expire within 48 hours;")
    assert "Repair discovery" not in message and "chat/" not in message
    assert kw["fingerprint"] == ["catalog-freshness", "promo-host"]


@pytest.mark.parametrize(
    ("provider", "rolling_ids"),
    [(provider, ids) for provider, ids in sorted(route_health.ROW_ONLY_PRICE_DEADLINES.items())],
)
def test_rolling_row_ceilings_page_only_when_refresh_stops_renewing_them(monkeypatch, provider, rolling_ids):
    # Each published refresh moves these ceilings to the most recent 12-hour boundary
    # plus a day, so they always sit 12-24 hours out; that is not an alert, and
    # it is never a provider-wide one while the provider's other routes serve.
    now = datetime(2026, 12, 9, 16, tzinfo=UTC)
    rolling = sorted(rolling_ids)

    def endpoints(deadline):
        return [
            SimpleNamespace(provider=provider, model_id=model, catalog_valid_until=deadline) for model in rolling
        ] + [SimpleNamespace(provider=provider, model_id="other/chat", catalog_valid_until=None)]

    events = []
    monkeypatch.setattr("trusted_router.synthetic.alerts.ops_alert", lambda message, **kw: events.append((message, kw)))
    assert route_health.report_catalog_freshness(endpoints=endpoints(now + timedelta(hours=20)), now=now) == []
    assert events == []
    stale = now + timedelta(hours=route_health.ROLLING_ROW_DEADLINE_WARNING_HOURS) - timedelta(minutes=1)
    assert route_health.report_catalog_freshness(endpoints=endpoints(stale), now=now) == [provider]
    (message, _kw), = events
    assert message.startswith(f"catalog-freshness: {provider} models {', '.join(rolling)} expire within "
        f"{route_health.ROLLING_ROW_DEADLINE_WARNING_HOURS} hours;")
    assert "Repair discovery" not in message
    events.clear()
    assert route_health.report_catalog_freshness(endpoints=endpoints(now), now=now) == [provider]
    assert f"{provider} models" in events[0][0] and " expired; " in events[0][0]


SALE_END = datetime(2026, 12, 28, 7, 59, tzinfo=UTC)


def _sale_alerts(monkeypatch, now, refreshed, *, others=()):
    """What a provider's sale that ends at SALE_END reports at `now`."""
    events = []
    monkeypatch.setattr("trusted_router.synthetic.alerts.ops_alert", lambda message, **kw: events.append(message))
    endpoints = [
        SimpleNamespace(provider="sale-host", model_id=f"sale/{name}", catalog_valid_until=deadline)
        for name, deadline in [("a", SALE_END), ("b", SALE_END), *others]
    ]
    flagged = route_health.report_catalog_freshness(endpoints=endpoints, now=now, refreshed_at=lambda _: refreshed)
    assert flagged == (["sale-host"] if events else [])
    return events


@pytest.mark.parametrize("others", [(), [("listed", None)]], ids=["every route", "some routes"])
def test_a_published_price_end_is_reported_only_if_the_refresh_does_not_replace_it(monkeypatch, others):
    # A sale's end date is no fault: the hourly refresh reads the next price
    # by itself. It becomes one when the route is still ended hours later.
    grace = timedelta(hours=route_health.PUBLISHED_PRICE_END_GRACE_HOURS)
    second = timedelta(seconds=1)
    for now in (SALE_END - timedelta(hours=47), SALE_END - second, SALE_END, SALE_END + grace - second):
        assert _sale_alerts(monkeypatch, now, now - timedelta(hours=1), others=others) == []
    now = SALE_END + grace
    (message,) = _sale_alerts(monkeypatch, now, now - timedelta(hours=1), others=others)
    assert " expired; deadline=2026-12-28T07:59:00+00:00." in message
    assert "last renewed" not in message


@pytest.mark.parametrize(
    ("refreshed_before", "says"),
    [
        (timedelta(hours=24), None),
        (timedelta(hours=24, seconds=1), "last renewed its price list 1 days ago"),
        (timedelta(days=12), "last renewed its price list 12 days ago"),
    ],
)
def test_without_a_working_refresh_the_end_is_reported_two_days_ahead(monkeypatch, refreshed_before, says):
    # Nothing will bring the next price, or renew the list, by itself.
    now = SALE_END - timedelta(hours=47)
    events = _sale_alerts(monkeypatch, now, now - refreshed_before)
    if says is None:
        assert events == []
        return
    (message,) = events
    assert message.startswith("catalog-freshness: sale-host expires within 48 hours;")
    assert says in message


@pytest.mark.parametrize("refreshed", [None, SALE_END], ids=["unknown", "later than now"])
def test_a_refresh_time_that_proves_nothing_keeps_the_early_warning(monkeypatch, refreshed):
    (message,) = _sale_alerts(monkeypatch, SALE_END - timedelta(hours=47), refreshed)
    assert "expires within 48 hours" in message and "last renewed" not in message


def test_a_working_refresh_does_not_quiet_a_rolling_ceiling_it_stopped_renewing(monkeypatch):
    provider, models = next(iter(sorted(route_health.ROW_ONLY_PRICE_DEADLINES.items())))
    now = datetime(2026, 12, 9, 16, tzinfo=UTC)
    monkeypatch.setattr("trusted_router.synthetic.alerts.ops_alert", lambda *a, **kw: None)
    endpoints = [
        SimpleNamespace(provider=provider, model_id=sorted(models)[0], catalog_valid_until=now + timedelta(hours=5)),
        SimpleNamespace(provider=provider, model_id="other/chat", catalog_valid_until=None),
    ]
    assert route_health.report_catalog_freshness(
        endpoints=endpoints, now=now, refreshed_at=lambda _: now - timedelta(hours=1),
    ) == [provider]


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ('{"generated_at": "2026-12-26T14:46:24Z"}', datetime(2026, 12, 26, 14, 46, 24, tzinfo=UTC)),
        ('{"generated_at": "2026-12-26T14:46:24"}', None),
        ('{"generated_at": 5}', None),
        ("{}", None),
        ("[]", None),
        ("not json", None),
        (None, None),
    ],
)
def test_the_refresh_time_is_the_bundled_lists_own_or_unknown(monkeypatch, tmp_path, body, expected):
    from trusted_router import catalog_ingest

    monkeypatch.setattr(catalog_ingest, "_PROVIDER_MODELS_DIR", tmp_path)
    if body is not None:
        (tmp_path / "sale-host.json").write_text(body, encoding="utf-8")
    assert catalog_ingest.provider_manifest_refreshed_at("sale-host") == expected


@pytest.mark.parametrize("kind", ["availability", "degradation"])
def test_sustained_availability_alert_does_not_include_provider_text(monkeypatch, kind):
    events = []
    monkeypatch.setattr("trusted_router.synthetic.alerts.ops_alert", lambda message, **kw: events.append((message, kw)))
    flag = route_health.RouteHealthFlag("near-ai", "m", 6, 6, 1.0, "error", "PRIVATE", kind)
    route_health.report_route_health([flag], now=DIGEST_HOUR)
    assert len(events) == 1
    assert "PRIVATE" not in repr(events)
    assert events[0][1]["fingerprint"] == (
        ["route-availability", "near-ai", "m"] if kind == "availability"
        else ["route-degradation-digest", "2026-11-18"]
    )


@pytest.mark.parametrize(
    ("error_type", "error_status", "suffix"),
    [
        ("insufficient_quota", 402, " (latest: insufficient_quota, HTTP 402)"),
        ("TimeoutError", None, " (latest: TimeoutError)"),
        (None, 503, " (latest: HTTP 503)"),
        # Negative controls: provider-shaped text and impossible statuses
        # never reach the alert, and nothing usable means no suffix at all.
        ("PRIVATE provider text sk-123", 502, " (latest: HTTP 502)"),
        ("x" * 65, None, ""),
        ("", 0, ""),
        (None, 9999, ""),
        (None, None, ""),
    ],
)
@pytest.mark.parametrize("kind", ["availability", "degradation"])
def test_availability_alert_carries_only_error_class_and_status(
    monkeypatch, kind, error_type, error_status, suffix,
):
    events = []
    monkeypatch.setattr("trusted_router.synthetic.alerts.ops_alert", lambda message, **kw: events.append((message, kw)))
    flag = route_health.RouteHealthFlag(
        "chutes", "m", 24, 6, 0.25, error_type, "PRIVATE", kind, newest_error_status=error_status,
    )
    route_health.report_route_health([flag], now=DIGEST_HOUR)
    (message, kw), = events
    if kind == "degradation":
        assert message.endswith("chutes/m 6/24 (25%)" + suffix)
        assert kw["fingerprint"] == ["route-degradation-digest", "2026-11-18"]
    else:
        assert message.endswith("minutes" + suffix)
        assert kw["fingerprint"] == ["route-availability", "chutes", "m"]
    assert "PRIVATE" not in message and "sk-" not in message


def _flag(provider, kind="degradation", **kw):
    return route_health.RouteHealthFlag(
        provider, "glm-5.3-flash", 28, 7, 0.25, "provider_error", "PRIVATE sk-1", kind,
        newest_error_status=502, **kw,
    )


def test_flaky_route_only_logs_outside_the_daily_digest_hour(monkeypatch, caplog):
    events = []
    monkeypatch.setattr("trusted_router.synthetic.alerts.ops_alert", lambda message, **kw: events.append((message, kw)))
    off_hour = DIGEST_HOUR.replace(hour=(route_health.DEGRADATION_DIGEST_HOUR_UTC + 1) % 24)
    with caplog.at_level("WARNING", logger="trusted_router.synthetic.route_health"):
        route_health.report_route_health([_flag("near-ai")], now=off_hour)
    assert events == []
    assert "route-degradation: near-ai/glm-5.3-flash failed 7/28" in caplog.text
    assert "PRIVATE" not in caplog.text and "sk-" not in caplog.text


def test_daily_digest_groups_every_flaky_route_into_one_alert_and_outages_still_page(monkeypatch):
    events = []
    monkeypatch.setattr("trusted_router.synthetic.alerts.ops_alert", lambda message, **kw: events.append((message, kw)))
    flags = [_flag("near-ai"), _flag("fortanix"), _flag("zro", kind="availability")]
    route_health.report_route_health(flags, now=DIGEST_HOUR)
    digest = [e for e in events if e[1]["fingerprint"][0] == "route-degradation-digest"]
    pages = [e for e in events if e[1]["fingerprint"][0] == "route-availability"]
    (message, kw), = digest
    assert message.startswith("route-degradation daily digest 2026-11-18: 2 flaky routes")
    assert message.index("fortanix/") < message.index("near-ai/")
    assert kw["tags"] == {"degraded_routes": "2"}
    assert [e[1]["fingerprint"] for e in pages] == [["route-availability", "zro", "glm-5.3-flash"]]
    # The next day's digest is a new issue, not a reopened one.
    events.clear()
    route_health.report_route_health(flags[:1], now=DIGEST_HOUR + timedelta(days=1))
    assert events[0][1]["fingerprint"] == ["route-degradation-digest", "2026-11-19"]
    assert events[0][0].startswith("route-degradation daily digest 2026-11-19: 1 flaky route failed")


def test_availability_alerts_never_quarantine_routes(monkeypatch):
    from trusted_router.config import Settings
    from trusted_router.synthetic.remediator import _detect_route_quarantine

    flags = [
        route_health.RouteHealthFlag("near-ai", "m", 6, 6, 1.0, "timeout", None, "availability"),
        route_health.RouteHealthFlag("degraded", "m", 24, 6, 0.25, "timeout", None, "degradation"),
        route_health.RouteHealthFlag("broken", "n", 6, 6, 1.0, "not_found", None),
    ]
    monkeypatch.setattr(route_health, "evaluate_route_health", lambda _store: flags)
    decisions = _detect_route_quarantine(Settings(environment="test"))
    assert [decision.subject for decision in decisions] == ["broken/n"]
