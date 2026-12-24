from __future__ import annotations

import datetime as dt
import json
import logging
import queue
import runpy
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import trusted_router.marketing_funnel as funnel
from trusted_router.acquisition import record_successful_api_call
from trusted_router.axiom_config import _DroppingQueueHandler
from trusted_router.main import _ApplicationConsoleFormatter


def test_creative_survives_real_signup_activation_payment_and_axiom_queue(
    client: TestClient, caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="trusted_router.acquisition")
    assert client.get(
        "/openrouter-alternative?utm_source=google&utm_medium=cpc"
        "&utm_campaign=creative_regression&utm_content=privacy_a&gclid=test-click"
    ).status_code == 200
    assert client.post("/analytics/events", json={"event": "landing_engaged"}).status_code == 204
    signup = client.post("/v1/signup", json={"email": "creative@example.com"})
    assert signup.status_code == 201
    workspace_id = signup.json()["data"]["workspace_id"]
    assert client.get("/?utm_source=other&utm_content=later_visit").status_code == 200
    record_successful_api_call(workspace_id, model="test/model", provider="test")
    response = client.post("/v1/internal/stripe/webhook", json={
        "id": "evt_creative_regression",
        "type": "checkout.session.completed",
        "data": {"object": {
            "amount_total": 500, "payment_intent": "pi_creative_regression",
            "currency": "usd",
            "payment_status": "paid", "metadata": {"workspace_id": workspace_id},
        }},
    })
    assert response.status_code == 200
    stages = {
        "acquisition.landing_engaged", "acquisition.signup_completed",
        "acquisition.first_successful_api_call", "acquisition.credit_purchase_completed",
    }
    handler = _DroppingQueueHandler(queue.Queue())
    seen = set()
    for record in caplog.records:
        if record.getMessage() not in stages:
            continue
        record.prompt = "private-prompt-canary"
        record.output = "private-output-canary"
        prepared = handler.prepare(record)
        assert getattr(prepared, "creative_id", None) == "privacy_a"
        assert prepared.utm_content == "[Filtered]"
        assert prepared.prompt == prepared.output == "[Filtered]"
        cloud_record = json.loads(_ApplicationConsoleFormatter().format(record))
        assert cloud_record["creative_id"] == "privacy_a"
        assert "prompt" not in cloud_record and "output" not in cloud_record
        assert "private-prompt-canary" not in json.dumps(prepared.__dict__)
        assert "private-output-canary" not in json.dumps(prepared.__dict__)
        seen.add(record.getMessage())
    assert seen == stages


def test_creative_alias_still_scrubs_secret_values() -> None:
    handler = _DroppingQueueHandler(queue.Queue())
    record = logging.makeLogRecord({
        "msg": "acquisition.signup_completed", "levelno": logging.INFO,
        "creative_id": "sk-tr-v1-private-secret-canary",
        "first_creative_id": "ghp_private-secret-canary",
    })
    prepared = handler.prepare(record)
    assert prepared.creative_id == "[Filtered]"
    assert prepared.first_creative_id == "[Filtered]"


def _event(event: str, creative: str = "[Filtered]") -> dict[str, object]:
    return {
        "event": event, "anonymous_fingerprint": "a" * 64,
        "first_at": "2026-09-01T12:00:00Z", "events": 1,
        "utm_source": "creator", "utm_medium": "sponsorship",
        "utm_campaign": "creator_pilot", "utm_content": creative,
        "landing_path": "/for-developers", "revenue_microdollars": 5_000_000,
    }


@pytest.mark.parametrize("query", [funnel.build_axiom_funnel_query, funnel.build_axiom_cohort_query])
def test_query_normalizes_creative_before_aggregation(query) -> None:
    apl = query("test-logs")
    assert "column_ifexists('creative_id', '')" in apl
    assert apl.index("creative_id") < apl.index("summarize")


@pytest.mark.parametrize("old", [None, "", "[Filtered]", "legacy"])
def test_summary_prefers_new_creative_identifier(old: str | None) -> None:
    record = _event("acquisition.signup_completed")
    record.update(utm_content=old, creative_id="new_creative", people=2)
    rows = funnel.aggregate_funnel_rows([record], creative="new_creative")
    assert len(rows) == 1
    assert rows[0].signups == 2


def test_recovery_uses_matching_evidence_without_duplicating_payments() -> None:
    record = _event("acquisition.credit_purchase_completed")
    evidence = _event("acquisition.credit_purchase_completed", "mehul_demo")
    fixed, counts = funnel.recover_creative_attribution([record], [evidence, evidence])
    assert len(fixed) == 1
    assert fixed[0]["creative_id"] == "mehul_demo"
    assert fixed[0]["events"] == 1
    assert fixed[0]["revenue_microdollars"] == 5_000_000
    assert "creative_id" not in record
    assert counts["recovered_records"] == 1
    assert counts["unresolved_records"] == 0


@pytest.mark.parametrize("change", [
    {"anonymous_fingerprint": "b" * 64}, {"utm_campaign": "another_campaign"},
    {"event": "acquisition.signup_completed"}, {"landing_path": "/other"},
    {"experiment_cell_id": "another_cell"},
])
def test_recovery_never_guesses_across_visitors_or_touches(change) -> None:
    record = _event("acquisition.credit_purchase_completed")
    evidence = _event("acquisition.credit_purchase_completed", "mehul_demo")
    evidence.update(change)
    fixed, counts = funnel.recover_creative_attribution([record], [evidence])
    assert "creative_id" not in fixed[0]
    assert counts["unresolved_records"] == 1


def test_recovery_requires_unambiguous_evidence_and_keeps_existing_id() -> None:
    record = _event("acquisition.signup_completed")
    evidence = [_event("acquisition.signup_completed", name) for name in ("a", "b")]
    fixed, counts = funnel.recover_creative_attribution([record], evidence)
    assert "creative_id" not in fixed[0]
    assert counts["unresolved_records"] == 1
    record["creative_id"] = "original"
    fixed, counts = funnel.recover_creative_attribution([record], evidence)
    assert fixed[0]["creative_id"] == "original"
    assert counts["recovered_records"] == 0


@pytest.mark.parametrize("change", [
    {"events": 2}, {"first_at": "2026-09-02T12:00:00Z"},
])
def test_recovery_rejects_incomplete_or_different_time_evidence(change) -> None:
    record = _event("acquisition.credit_purchase_completed")
    record.update(change)
    evidence = _event("acquisition.credit_purchase_completed", "mehul_demo")
    fixed, counts = funnel.recover_creative_attribution([record], [evidence])
    assert "creative_id" not in fixed[0]
    assert counts["unresolved_records"] == 1


def test_capped_axiom_results_are_split_without_counting_partial_parent(monkeypatch) -> None:
    report = runpy.run_path(str(Path(__file__).resolve().parents[1] / "scripts/marketing_funnel_report.py"))
    start = dt.datetime(2026, 9, 1, tzinfo=dt.UTC)
    midpoint = start + dt.timedelta(hours=12)
    end = start + dt.timedelta(days=1)
    calls = []

    def run(command, **kwargs):
        left = command[command.index("--start-time") + 1]
        right = command[command.index("--end-time") + 1]
        calls.append((left, right))
        assert f"_time >= datetime({left}) and _time < datetime({right})" in command[2]
        assert kwargs["timeout"] == 120
        if (left, right) == (start.isoformat(), end.isoformat()):
            rows = [{"partial": True}] * 1000
        else:
            rows = [_event("acquisition.credit_purchase_completed", "creative_a")]
        return subprocess.CompletedProcess(command, 0, "\n".join(json.dumps(row) for row in rows), "")

    monkeypatch.setattr(subprocess, "run", run)
    records = report["fetch_axiom_cohort_records"]("axiom", "test", start_at=start, end_at=end)
    assert calls == [(start.isoformat(), end.isoformat()),
                     (start.isoformat(), midpoint.isoformat()),
                     (midpoint.isoformat(), end.isoformat())]
    assert len(records) == 2
    assert sum(row["revenue_microdollars"] for row in records) == 10_000_000
    assert all("partial" not in row for row in records)


@pytest.mark.parametrize("exit_code", [0, 1])
def test_axiom_report_fails_closed_on_unreadable_or_irreducible_window(monkeypatch, exit_code) -> None:
    report = runpy.run_path(str(Path(__file__).resolve().parents[1] / "scripts/marketing_funnel_report.py"))
    monkeypatch.setattr(subprocess, "run", lambda command, **kwargs:
                        subprocess.CompletedProcess(command, exit_code, '{}\n' * 1000, 'failed'))
    start = dt.datetime(2026, 9, 1, tzinfo=dt.UTC)
    with pytest.raises(SystemExit):
        report["fetch_axiom_cohort_records"](
            "axiom", "test", start_at=start, end_at=start + dt.timedelta(seconds=1),
        )


def test_cloud_evidence_retains_only_safe_metadata_and_cohort_uses_new_id() -> None:
    record = _event("acquisition.landing_engaged")
    record.update(creative_id="mehul_demo", prompt="private", email="person@example.com")
    cloud = funnel.parse_cloud_logging_acquisition_events(json.dumps([
        {"timestamp": "2026-09-01T12:00:00Z", "jsonPayload": record},
    ]))
    assert "prompt" not in cloud[0] and "email" not in cloud[0]
    assert cloud[0]["creative_id"] == "mehul_demo"
    rows = funnel.aggregate_cohort_funnel_rows(
        cloud, cohort_start=dt.datetime(2026, 9, 1, tzinfo=dt.UTC),
        cohort_end=dt.datetime(2026, 9, 2, tzinfo=dt.UTC),
        observed_through=dt.datetime(2026, 9, 3, tzinfo=dt.UTC),
    )
    assert rows[0].creative == "mehul_demo"


def test_unrecoverable_creative_is_explicit_and_cannot_win_experiment() -> None:
    record = _event("acquisition.signup_completed")
    record["people"] = 3
    row = funnel.aggregate_funnel_rows([record])[0]
    assert row.creative == "(unattributed)"
    row.engaged_visitors = 200
    row.activated_users = 20
    assert funnel.experiment_state(row) == "attribution_incomplete"


def _signup_cloud_record(**fields: object) -> dict[str, object]:
    record = logging.makeLogRecord({
        "name": "trusted_router.acquisition", "msg": "acquisition.signup_completed",
        "levelno": logging.INFO, "levelname": "INFO", "event": "acquisition.signup_completed",
        **fields,
    })
    return json.loads(_ApplicationConsoleFormatter().format(record))


def test_signup_cloud_log_keeps_first_touch_apart_from_last_touch(
    client: TestClient, caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="trusted_router.acquisition")
    assert client.get(
        "/openrouter-alternative?utm_source=Reddit&utm_medium=social"
        "&utm_campaign=someone.private@example.com",
        headers={"referer": "https://www.reddit.com/r/LocalLLaMA/comments/private-thread-canary/"},
    ).status_code == 200
    assert client.get("/?utm_source=newsletter&utm_medium=email&utm_campaign=later").status_code == 200
    assert client.post("/v1/signup", json={"email": "first-touch@example.com"}).status_code == 201

    records = [
        json.loads(_ApplicationConsoleFormatter().format(r))
        for r in caplog.records
        if r.getMessage() in {"acquisition.signup_completed", "acquisition.api_key_created"}
    ]
    assert len(records) == 2
    for cloud_record in records:
        assert cloud_record["first_referrer_domain"] == "www.reddit.com"
        assert cloud_record["first_utm_source"] == "reddit"
        assert cloud_record["first_utm_medium"] == "social"
        assert cloud_record["first_touch_basis"] == "stored_cookie"
        assert cloud_record["signup_provider"] == "email"
        assert (cloud_record["utm_source"], cloud_record["utm_campaign"]) == ("newsletter", "later")
        # The first campaign text and landing path are not logged at all, and neither
        # is the referring URL's path, the account's email, or its domain.
        assert "first_utm_campaign" not in cloud_record
        assert "first_landing_path" not in cloud_record
        serialized = json.dumps(cloud_record)
        for private in ("private-thread-canary", "someone.private", "first-touch@example.com"):
            assert private not in serialized
        assert "customer_domain" not in cloud_record


@pytest.mark.parametrize(
    ("field", "raw", "expected"),
    [
        ("first_utm_source", "Reddit", "reddit"),
        ("first_utm_source", "hn", "hn"),
        ("first_utm_source", "nyc", "nyc"),
        ("first_utm_medium", "paid_search", "paid_search"),
        ("first_utm_source", "token-exchange", "token-exchange"),
        ("first_utm_source", "someone.private@example.com", "other"),
        ("first_utm_source", "someone.private%40example.com", "other"),
        ("first_utm_medium", "redirect?token=private-canary", "other"),
        ("first_utm_medium", "--password private-canary", "other"),
        ("first_utm_medium", "password-private-canary", "other"),
        ("first_utm_source", "Bearer private-canary", "other"),
        ("first_utm_source", "sk-tr-v1-private-canary", "other"),
        ("first_utm_source", "x" * 41, "other"),
        ("first_referrer_domain", "news.ycombinator.com", "news.ycombinator.com"),
        ("first_referrer_domain", "gemini.google.com", "gemini.google.com"),
        ("first_referrer_domain", "WWW.Google.com.hk.", "www.google.com.hk"),
        ("first_referrer_domain", "203.0.113.7", "ip-address"),
        ("first_referrer_domain", "someone.private@example.com", "other"),
        ("first_referrer_domain", "localhost", "other"),
        ("first_touch_basis", "stored_cookie", "stored_cookie"),
        ("first_touch_basis", "someone.private@example.com", "other"),
        ("first_utm_source", "203.0.113.7", "ip-address"),
        ("first_utm_source", "2001:db8::7", "ip-address"),
        ("first_utm_source", "www.reddit.com", "www.reddit.com"),
        ("first_utm_source", "4155550137", "other"),
        ("first_utm_medium", "0123456789abcdef0123456789abcdef", "other"),
        ("first_utm_source", "user-8675309", "other"),
        ("first_referrer_domain", "sk-tr-v1-private-canary.example.com", "other"),
        ("first_referrer_domain", "4155550137.example.com", "other"),
        ("first_referrer_domain", "0123456789abcdef0123.example.com", "other"),
        ("first_referrer_domain", "t.co", "t.co"),
        ("first_referrer_domain", "chatgpt.com", "chatgpt.com"),
        ("first_referrer_domain", "old.reddit.com", "old.reddit.com"),
        ("first_referrer_domain", "2001:db8::7", "ip-address"),
        ("first_utm_source", "gho_privatecanary", "other"),
        ("first_utm_source", "ghs_privatecanary", "other"),
        ("first_utm_medium", "GOCSPX-privatecanary", "other"),
        ("first_referrer_domain", "ghu_privatecanary.example.com", "other"),
        ("first_referrer_domain", "newsletter:dec", "other"),
        ("first_referrer_domain", "blog.2026", "other"),
        ("first_referrer_domain", "[2001:db8::7]", "ip-address"),
        ("first_utm_source", "newsletter:dec", "other"),
        ("first_utm_source", "sk_" + "live_syntheticcanaryexample", "other"),  # split so secret scanners skip the fake key
        ("first_utm_source", "xaat-analyticalcanary", "other"),
        ("first_utm_source", "xapt-analyticalcanary", "other"),
        ("first_utm_source", "a6cc2fc4-70db-4b07-a1b1-74abf6e98b3f", "other"),
        ("first_referrer_domain", "a6cc2fc4-70db-4b07-a1b1-74abf6e98b3f.example.com", "other"),
        ("first_referrer_domain", "payroll.internal", "other"),
        ("first_referrer_domain", "devbox.local", "other"),
        ("first_referrer_domain", "wiki.localhost", "other"),
        ("first_referrer_domain", "mail.example.com..", "other"),
        ("first_referrer_domain", "203.0.113.7..", "other"),
        ("first_referrer_domain", "news.ycombinator.com.", "news.ycombinator.com"),
        ("first_utm_source", "Payroll.Internal", "other"),
        ("first_utm_source", "office-203.0.113.7", "other"),
        ("first_utm_medium", "203.0.113.7-email", "other"),
        ("first_utm_source", "access_token-canary", "other"),
        ("first_utm_source", "authorization-canary", "other"),
        ("first_utm_source", "credentials-canary", "other"),
        ("first_referrer_domain", "token-canary.example.com", "other"),
        ("first_utm_source", "adsk_live_canary", "other"),
        ("first_referrer_domain", "adsk-canary.example.com", "other"),
        ("first_utm_source", "sms-415-555-0137", "other"),
        ("first_utm_medium", "call_415_555_0137", "other"),
        ("first_referrer_domain", "sms-415-555.0137x.example.com", "other"),
        ("first_referrer_domain", "call-415-555-0137.example.com", "other"),
        ("first_utm_source", "q4-2026", "q4-2026"),
        ("first_referrer_domain", "alice-nas.home.arpa", "other"),
        ("first_utm_source", "alice-nas.home.arpa", "other"),
        ("first_referrer_domain", "printer.lan", "other"),
        ("first_referrer_domain", "wiki.corp", "other"),
        ("signup_provider", "metamask", "metamask"),
        ("signup_provider", "github", "github"),
    ],
)
def test_first_touch_fields_are_allowlisted_labels(field: str, raw: str, expected: str) -> None:
    cloud_record = _signup_cloud_record(**{field: raw})
    assert cloud_record[field] == expected
    assert "private" not in json.dumps(cloud_record)


def test_first_touch_free_text_and_paths_never_reach_cloud_log() -> None:
    cloud_record = _signup_cloud_record(
        first_utm_campaign="campaign-private-canary",
        first_landing_path="/keys/key_private-canary",
        signup_path="/invite/private-canary",
        customer_domain="private-canary.example",
    )
    assert "private" not in json.dumps(cloud_record)


def test_every_token_exchange_domain_and_market_survives() -> None:
    from trusted_router.acquisition import EXCHANGE_MARKET_SLUGS
    from trusted_router.exchange_analytics import EXCHANGE_DOMAINS

    for domain in sorted(EXCHANGE_DOMAINS):
        for market in sorted(EXCHANGE_MARKET_SLUGS):
            cloud_record = _signup_cloud_record(first_referrer_domain=domain, first_utm_source=market)
            assert cloud_record["first_referrer_domain"] == domain
            assert cloud_record["first_utm_source"] == market


@pytest.mark.parametrize(
    ("referrer", "expected"),
    [("teamwiki", "other"), ("203.0.113.7", "ip-address"), ("news.ycombinator.com", "news.ycombinator.com")],
)
def test_source_copied_from_referrer_gets_host_checks(referrer: str, expected: str) -> None:
    # With no utm_source the referring host becomes the source, so both fields agree.
    cloud_record = _signup_cloud_record(
        first_referrer_domain=referrer, first_utm_source=referrer, first_utm_medium="referral",
    )
    assert cloud_record["first_referrer_domain"] == expected
    assert cloud_record["first_utm_source"] == expected


def test_source_matching_referrer_in_other_case_gets_host_checks() -> None:
    cloud_record = _signup_cloud_record(first_referrer_domain="teamwiki", first_utm_source="TeamWiki")
    assert cloud_record["first_referrer_domain"] == cloud_record["first_utm_source"] == "other"


def test_source_matching_referrer_with_trailing_dot_gets_host_checks() -> None:
    cloud_record = _signup_cloud_record(first_referrer_domain="teamwiki.", first_utm_source="TeamWiki")
    assert cloud_record["first_referrer_domain"] == cloud_record["first_utm_source"] == "other"


def test_referrer_match_only_affects_source() -> None:
    cloud_record = _signup_cloud_record(
        first_referrer_domain="email", first_utm_source="newsletter", first_utm_medium="email",
        signup_provider="email",
    )
    assert cloud_record["first_referrer_domain"] == "other"
    assert (cloud_record["first_utm_medium"], cloud_record["signup_provider"]) == ("email", "email")


def test_explicit_single_word_source_is_kept() -> None:
    cloud_record = _signup_cloud_record(first_referrer_domain="www.google.com", first_utm_source="newsletter")
    assert cloud_record["first_utm_source"] == "newsletter"


def test_truncated_referrer_host_is_not_logged(client: TestClient, caplog: pytest.LogCaptureFixture) -> None:
    # The capture step keeps 128 characters, which here cuts ".home.arpa" to ".home.a".
    caplog.set_level(logging.INFO, logger="trusted_router.acquisition")
    host = "x" * 60 + "." + "y" * 60 + ".home.arpa"
    assert client.get("/", headers={"referer": f"https://{host}/"}).status_code == 200
    assert client.get("/?utm_source=newsletter&utm_medium=email").status_code == 200
    assert client.post("/v1/signup", json={"email": "long-host@example.com"}).status_code == 201
    [record] = [r for r in caplog.records if r.getMessage() == "acquisition.signup_completed"]
    cloud_record = json.loads(_ApplicationConsoleFormatter().format(record))
    assert cloud_record["first_referrer_domain"] == cloud_record["first_utm_source"] == "other"


@pytest.mark.parametrize(
    ("host", "expected"),
    [
        ("x" * 62 + "." + "y" * 59 + ".com", "kept"),  # 126 characters
        ("x" * 62 + "." + "y" * 60 + ".com", "other"),  # 127 characters
        ("x" * 62 + "." + "y" * 60 + ".com.", "other"),  # 127 after the trailing dot
    ],
)
def test_referrer_host_length_boundary(host: str, expected: str) -> None:
    cloud_record = _signup_cloud_record(first_referrer_domain=host)
    assert cloud_record["first_referrer_domain"] == (host.rstrip(".") if expected == "kept" else "other")
