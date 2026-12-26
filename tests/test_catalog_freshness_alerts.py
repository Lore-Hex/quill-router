import json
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
SALE_PROVIDER = "subquadratic"
HOUR = timedelta(hours=1)
SECOND = timedelta(seconds=1)


@pytest.fixture
def price_lists(monkeypatch, tmp_path):
    """Write the bundled price list of a provider, renewed at a given time."""
    from trusted_router import catalog_ingest

    monkeypatch.setattr(catalog_ingest, "_PROVIDER_MODELS_DIR", tmp_path)

    def write(name, renewed):
        body = renewed if isinstance(renewed, str) else json.dumps({"generated_at": renewed.isoformat()})
        (tmp_path / f"{name}.json").write_text(body, encoding="utf-8")

    return write


@pytest.fixture
def alerts(monkeypatch):
    sent = []
    monkeypatch.setattr("trusted_router.synthetic.alerts.ops_alert", lambda message, **kw: sent.append((message, kw)))
    return sent


def _deadlines(provider, *deadlines):
    return [
        SimpleNamespace(provider=provider, model_id=f"{provider}/{number}", catalog_valid_until=deadline)
        for number, deadline in enumerate(deadlines)
    ]


@pytest.mark.parametrize("others", [(), (None,)], ids=["every route", "some routes"])
def test_a_sale_that_ends_by_itself_is_reported_only_if_its_routes_stay_off_sale(price_lists, alerts, others):
    # The refresh has the end and the next price already, so nobody has to do
    # anything before the end. Twelve hours after it, the refresh or its rollout
    # has failed.
    routes = _deadlines(SALE_PROVIDER, SALE_END, SALE_END, *others)
    for now in (SALE_END - 47 * HOUR, SALE_END, SALE_END + 12 * HOUR - SECOND):
        price_lists(SALE_PROVIDER, now - 24 * HOUR)
        assert route_health.report_catalog_freshness(endpoints=routes, now=now) == []
    now = SALE_END + 12 * HOUR
    price_lists(SALE_PROVIDER, now - HOUR)
    assert route_health.report_catalog_freshness(endpoints=routes, now=now) == [SALE_PROVIDER]
    ((message, _),) = alerts
    assert " expired; deadline=2026-12-28T07:59:00+00:00." in message


@pytest.mark.parametrize(
    ("now", "reported"),
    [
        (SALE_END - 20 * HOUR, "/1 expire within 48 hours; deadline=2026-12-28T17:59:00+00:00."),
        (SALE_END + 11 * HOUR, "/1 expired; deadline=2026-12-28T17:59:00+00:00."),
        # Its own models are still off sale, so nothing brought their next price.
        (SALE_END + 12 * HOUR, f"/0, {SALE_PROVIDER}/1 expired; deadline=2026-12-28T07:59:00+00:00."),
    ],
    ids=["before it", "after both", "after its grace"],
)
def test_a_sale_that_ends_by_itself_hides_no_other_end_of_its_provider(price_lists, alerts, now, reported):
    price_lists(SALE_PROVIDER, now - HOUR)
    routes = _deadlines(SALE_PROVIDER, SALE_END, SALE_END + 10 * HOUR, None)
    assert route_health.report_catalog_freshness(endpoints=routes, now=now) == [SALE_PROVIDER]
    ((message, _),) = alerts
    assert message.startswith(f"catalog-freshness: {SALE_PROVIDER} models {SALE_PROVIDER}{reported}")


@pytest.mark.parametrize(
    ("provider", "renewed"),
    [
        # Our own review date of prices that only LithosAI's console shows.
        ("lithosai", SALE_END - 48 * HOUR),
        # Its last price step was held until a person approved it.
        ("upstage", SALE_END - 48 * HOUR),
        # Nothing will bring the next price of this sale by itself.
        (SALE_PROVIDER, SALE_END - 47 * HOUR - 24 * HOUR - SECOND),
        (SALE_PROVIDER, SALE_END),
        (SALE_PROVIDER, "not json"),
    ],
    ids=["a review date", "an unapproved price", "a stuck list", "a list from the future", "an unreadable list"],
)
def test_an_end_that_needs_a_person_is_reported_two_days_ahead(price_lists, alerts, provider, renewed):
    price_lists(provider, renewed)
    now = SALE_END - 47 * HOUR
    assert route_health.report_catalog_freshness(endpoints=_deadlines(provider, SALE_END), now=now) == [provider]
    assert alerts[0][0].startswith(f"catalog-freshness: {provider} expires within 48 hours;")


def test_another_end_of_the_same_provider_is_reported_two_days_ahead(price_lists, alerts):
    # The next price after this end is known to nobody yet.
    end = SALE_END + timedelta(days=35)
    now = end - 47 * HOUR
    price_lists(SALE_PROVIDER, now - HOUR)
    assert route_health.report_catalog_freshness(endpoints=_deadlines(SALE_PROVIDER, end), now=now) == [SALE_PROVIDER]
    assert alerts[0][0].startswith(f"catalog-freshness: {SALE_PROVIDER} expires within 48 hours;")


def test_a_price_list_with_no_known_expiry_is_reported_at_once(price_lists, alerts):
    from trusted_router.provider_manifest_policy import EXPIRED_PROVIDER_MANIFEST

    price_lists(SALE_PROVIDER, SALE_END - HOUR)
    routes = _deadlines(SALE_PROVIDER, EXPIRED_PROVIDER_MANIFEST)
    assert route_health.report_catalog_freshness(endpoints=routes, now=SALE_END) == [SALE_PROVIDER]


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ('{"generated_at": "2026-12-26T14:46:24Z"}', datetime(2026, 12, 26, 14, 46, 24, tzinfo=UTC)),
        ('{"generated_at": "2026-12-26T16:46:24+02:00"}', datetime(2026, 12, 26, 14, 46, 24, tzinfo=UTC)),
        ('{"generated_at": "2026-12-26T14:46:24"}', None),
        ('{"generated_at": 5}', None),
        # No moment in UTC: before year 1, and after year 9999.
        ('{"generated_at": "0001-01-01T00:00:00+01:00"}', None),
        ('{"generated_at": "9999-12-31T23:59:59-01:00"}', None),
        ("{}", None),
        ("[]", None),
        ("not json", None),
        (None, None),
    ],
)
def test_the_refresh_time_is_the_bundled_lists_own_or_unknown(price_lists, body, expected):
    from trusted_router import catalog_ingest

    if body is not None:
        price_lists("a-host", body)
    found = catalog_ingest.provider_manifest_refreshed_at("a-host")
    assert found == expected
    assert found is None or found.tzinfo is UTC


def test_a_provider_with_two_price_lists_is_as_old_as_the_older_one(price_lists):
    from trusted_router import catalog_ingest

    price_lists("scaledown", SALE_END)
    for without_a_time in ("not json", "{}"):
        price_lists("scaledown_toolcall", without_a_time)
        assert catalog_ingest.provider_manifest_refreshed_at("scaledown") == SALE_END
    price_lists("scaledown_toolcall", SALE_END - HOUR)
    assert catalog_ingest.provider_manifest_refreshed_at("scaledown") == SALE_END - HOUR
    price_lists("onton", SALE_END)
    assert catalog_ingest.provider_manifest_refreshed_at("stealth") == SALE_END


def test_stuck_price_lists_are_named_once_a_day_oldest_first(alerts):
    lists = {
        "fresh": DIGEST_HOUR - 24 * HOUR, "newer": DIGEST_HOUR - 24 * HOUR - SECOND,
        "older": DIGEST_HOUR - 130 * HOUR, "fish-audio speech": DIGEST_HOUR - 36 * HOUR,
        "also": DIGEST_HOUR - 36 * HOUR,
    }
    for hour in range(24):
        now = DIGEST_HOUR.replace(hour=hour)
        if hour != route_health.DEGRADATION_DIGEST_HOUR_UTC:
            assert route_health.report_stuck_price_lists(lists=lists, now=now) == []
    assert alerts == []
    assert route_health.report_stuck_price_lists(lists=lists, now=DIGEST_HOUR) == [
        "older", "also", "fish-audio speech", "newer",
    ]
    ((message, kw),) = alerts
    assert "4 of 5 price lists" in message
    assert ": older (5.4 days), also (1.5 days), fish-audio speech (1.5 days), newer (1.0 days)." in message
    assert kw["fingerprint"] == ["price-lists-stuck", "2026-11-18"]


def test_no_stuck_price_list_sends_nothing(alerts):
    lists = {"fresh": DIGEST_HOUR - HOUR}
    assert route_health.report_stuck_price_lists(lists=lists, now=DIGEST_HOUR) == []
    assert alerts == []


def test_the_report_reads_the_lists_that_are_on_sale(price_lists, alerts, monkeypatch, tmp_path):
    # "off-sale" stands for a provider that is off on purpose: its list is not
    # refreshed, it has no route, and it is not reported.
    from trusted_router import catalog, refreshed_data

    monkeypatch.setattr(catalog, "MODEL_ENDPOINTS", {
        route.model_id: route for route in _deadlines("a-host", None) + _deadlines("by-hand", None)
    })
    monkeypatch.setattr(refreshed_data, "DIRECTORY", tmp_path)
    old = DIGEST_HOUR - 48 * HOUR
    price_lists("a-host", old)
    price_lists("off-sale", old)
    price_lists("speech_pricing", json.dumps({"source_checked_at": {"xai": DIGEST_HOUR.isoformat(), "minimax": old.isoformat()}}))
    price_lists("transcription_pricing", json.dumps({"source_checked_at": {"tinfoil": (old - HOUR).isoformat()}}))
    assert route_health.report_stuck_price_lists(now=DIGEST_HOUR) == ["tinfoil transcription", "a-host", "minimax speech"]
    assert "3 of 4 price lists" in alerts[0][0]


@pytest.mark.parametrize(
    "body",
    [
        "not json", "[]", "{}", '{"source_checked_at": null}', '{"source_checked_at": ["xai"]}',
        '{"source_checked_at": {"xai": "2026-11-01"}}', '{"source_checked_at": {"xai": "2026-11-01T10:00:00"}}',
        '{"source_checked_at": {"xai": 5}}', '{"source_checked_at": {"xai": "yesterday"}}', None,
    ],
)
def test_a_price_file_without_a_usable_time_does_not_stop_the_sweep(price_lists, alerts, monkeypatch, tmp_path, body):
    # The sweep goes on to the route-health checks after this report.
    from trusted_router import catalog, refreshed_data

    monkeypatch.setattr(catalog, "MODEL_ENDPOINTS", {})
    monkeypatch.setattr(refreshed_data, "DIRECTORY", tmp_path)
    if body is not None:
        price_lists("speech_pricing", body)
    price_lists("transcription_pricing", json.dumps({"source_checked_at": {"xai": (DIGEST_HOUR - 48 * HOUR).isoformat()}}))
    assert route_health.report_stuck_price_lists(now=DIGEST_HOUR) == ["xai transcription"]


def test_the_lists_of_the_frozen_catalog_are_found_by_their_providers():
    lists = route_health._price_lists_on_sale()
    assert {"openai", "anthropic", "alibaba", "scaledown", "stealth"} <= lists.keys()


@pytest.mark.live_catalog
def test_each_packaged_price_list_on_sale_can_be_read():
    """Names no provider: any of them can leave sale with the next refresh. A
    provider's second list counts too: its first one would answer for both."""
    from trusted_router import catalog, catalog_ingest

    lists = {
        path: provider
        for provider in {route.provider for route in catalog.MODEL_ENDPOINTS.values()}
        for name in catalog_ingest._PRICE_LIST_FILES.get(provider, (provider,))
        if (path := catalog_ingest._PROVIDER_MODELS_DIR / f"{name}.json").exists()
    }
    assert lists
    assert set(lists.values()) <= route_health._price_lists_on_sale().keys()
    for path in lists:
        assert catalog_ingest.price_list_time(json.loads(path.read_text(encoding="utf-8"))["generated_at"]), path.name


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
