"""Abuse tripwires: shared client sessions and first-week single-model spend.

Synthetic fixtures only. The ring shape reproduced here: freshly funded
workspaces, almost all spend on one model plus a tiny probe of a second, and
one client session id carried across the accounts.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
import threading
from typing import Any

import pytest

from tests.test_payment_logging_never_interrupts import broken_log
from trusted_router.config import Settings
from trusted_router.money import (
    DEFAULT_SIGNUP_CREDIT_MICRODOLLARS,
    MAX_SIGNUP_CREDIT_EVER_MICRODOLLARS,
)
from trusted_router.services import abuse_tripwires as tw
from trusted_router.storage import STORE
from trusted_router.storage_models import iso_now

NOW = dt.datetime(2026, 11, 25, 12, 0, tzinfo=dt.UTC)
USD = 1_000_000
FUNDED_LINE = tw.FUNDED_MIN_WORKSPACE_SPEND_MICRODOLLARS


class FakeReader:
    def __init__(self, sessions: list[dict[str, Any]] | None = None, spend: list[dict[str, Any]] | None = None) -> None:
        self.sessions = sessions or []
        self.lookback: list[dict[str, Any]] | Exception | None = None  # None: same as sessions
        self.spend = spend or []
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def shared_client_sessions(self, **kwargs: Any) -> list[dict[str, Any]]:
        self.calls.append(("sessions", kwargs))
        long_window = kwargs["limit"] == tw.LINKED_LOOKBACK_QUERY_LIMIT
        if long_window and self.lookback is not None:
            if isinstance(self.lookback, Exception):
                raise self.lookback
            return self.lookback
        return self.sessions

    def concentrated_model_spend(self, **kwargs: Any) -> list[dict[str, Any]]:
        self.calls.append(("spend", kwargs))
        return self.spend


def _iso(when: dt.datetime) -> str:
    return when.isoformat()


def _workspace(
    email: str,
    *,
    created: dt.datetime = NOW - dt.timedelta(days=2),
    first_topup: dt.datetime | None = None,
    github_created: dt.datetime | None = None,
    payer_matches: bool | None = None,
    paused: bool = False,
) -> str:
    result = STORE.signup(email=email)
    assert result is not None
    workspace = STORE.get_workspace(result.workspace.id)
    user = STORE.get_user(result.user.id)
    assert workspace is not None and user is not None
    workspace.created_at = _iso(created)
    user.created_at = _iso(created)
    if github_created is not None:
        STORE.set_user_github_identity(user.id, "someone", _iso(github_created))
    if payer_matches is not None:
        STORE.set_user_paypal_payer_match(user.id, payer_matches)
    if paused:
        workspace.billing_paused = True
    if first_topup is not None:
        from trusted_router.storage_models import AcquisitionAttribution

        STORE.create_acquisition_attribution(
            AcquisitionAttribution(
                workspace_id=workspace.id, anonymous_id="anon", first_touch={}, last_touch={},
                signup_provider="github",
            )
        )
        STORE.record_acquisition_purchase(workspace.id, amount_microdollars=25 * USD, occurred_at=_iso(first_topup))
    return workspace.id


def _spend(workspace_id: str, *, total: int, top: int, models: int) -> dict[str, Any]:
    return {
        "workspace_id": workspace_id, "total_microdollars": total, "top_model_microdollars": top,
        "models": models, "top_model": "vendor/one-model", "app": "Shared Client",
    }


def _capture(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, list[str], dict[str, str]]]:
    alerts: list[tuple[str, list[str], dict[str, str]]] = []

    def fake_ops_alert(message: str, *, fingerprint: list[str], tags: dict[str, str] | None = None, **_: Any) -> bool:
        alerts.append((message, fingerprint, tags or {}))
        return True

    monkeypatch.setattr(tw, "ops_alert", fake_ops_alert)
    return alerts


def test_ring_shape_fires_both_tripwires_with_signals_and_workspace_ids(monkeypatch: pytest.MonkeyPatch) -> None:
    alerts = _capture(monkeypatch)
    first = _workspace(
        "a@example.com", first_topup=NOW - dt.timedelta(days=1),
        github_created=NOW - dt.timedelta(days=2, seconds=20), payer_matches=False,
    )
    second = _workspace("b@example.com", first_topup=NOW - dt.timedelta(hours=5))
    reader = FakeReader(
        sessions=[{"session_id": "ses_synthetic1", "workspace_ids": [first, second], "app": "Shared Client"}],
        # 99.9% on one model plus a tiny probe of a second: models_used=1 misses it.
        spend=[_spend(first, total=40 * USD, top=39_960_000, models=2)],
    )

    emitted = tw.run_tripwire_sweep(reader, STORE, now=NOW)

    assert len(emitted) == 2
    session_alert, concentration_alert = (a[0] for a in alerts)
    assert "shared_session" in session_alert
    assert first in session_alert and second in session_alert
    assert "ses_synthetic1" not in session_alert  # digest only
    assert f"{first}[single_model_concentration,new_github_account,paypal_payer_mismatch]" in session_alert
    assert f"workspace={first}" in concentration_alert
    assert "signals=single_model_concentration,shared_session,new_github_account,paypal_payer_mismatch" in concentration_alert
    assert "models_used_1" not in concentration_alert
    assert alerts[1][2]["workspace_id"] == first
    # Query windows and thresholds are the module's.
    assert reader.calls[1][1]["min_share_basis_points"] == 9_500
    assert reader.calls[1][1]["min_total_microdollars"] == 5 * USD
    assert reader.calls[0][1]["min_workspaces"] == 2


def test_findings_alert_once_and_session_realerts_when_a_workspace_joins(monkeypatch: pytest.MonkeyPatch) -> None:
    alerts = _capture(monkeypatch)
    a = _workspace("a@example.com")
    b = _workspace("b@example.com")
    c = _workspace("c@example.com")
    reader = FakeReader(sessions=[{"session_id": "ses_x", "workspace_ids": [a, b]}])

    assert len(tw.run_tripwire_sweep(reader, STORE, now=NOW)) == 1
    assert tw.run_tripwire_sweep(reader, STORE, now=NOW) == []
    reader.sessions = [{"session_id": "ses_x", "workspace_ids": [a, b, c]}]
    assert len(tw.run_tripwire_sweep(reader, STORE, now=NOW)) == 1
    assert len(alerts) == 2


def test_models_used_one_is_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    alerts = _capture(monkeypatch)
    workspace = _workspace("a@example.com", first_topup=NOW - dt.timedelta(days=3), payer_matches=False)

    tw.run_tripwire_sweep(FakeReader(spend=[_spend(workspace, total=10 * USD, top=10 * USD, models=1)]), STORE, now=NOW)

    assert "signals=single_model_concentration,models_used_1,paypal_payer_mismatch" in alerts[0][0]


@pytest.mark.parametrize("models", [1, 2])
def test_concentration_alone_never_alerts(monkeypatch: pytest.MonkeyPatch, models: int) -> None:
    # A new customer topping up and spending it on one model is ordinary.
    alerts = _capture(monkeypatch)
    workspace = _workspace("a@example.com", first_topup=NOW - dt.timedelta(days=1), payer_matches=True)

    emitted = tw.run_tripwire_sweep(
        FakeReader(spend=[_spend(workspace, total=40 * USD, top=40 * USD - (models - 1), models=models)]),
        STORE, now=NOW,
    )

    assert emitted == []
    assert alerts == []


def _risky_workspace(signal: str) -> str:
    if signal == "new_github_account":
        return _workspace(
            "a@example.com", first_topup=NOW - dt.timedelta(days=1),
            github_created=NOW - dt.timedelta(days=2, seconds=20),
        )
    assert signal == "paypal_payer_mismatch"
    return _workspace("a@example.com", first_topup=NOW - dt.timedelta(days=1), payer_matches=False)


@pytest.mark.parametrize("signal", ["new_github_account", "paypal_payer_mismatch"])
def test_concentration_with_a_risk_signal_alerts(monkeypatch: pytest.MonkeyPatch, signal: str) -> None:
    # The carding shape (one model, freshly funded) still alerts once it carries a risk signal.
    assert signal in tw.RISK_CONTEXT_SIGNALS
    alerts = _capture(monkeypatch)
    workspace = _risky_workspace(signal)

    emitted = tw.run_tripwire_sweep(
        FakeReader(spend=[_spend(workspace, total=40 * USD, top=40 * USD, models=1)]), STORE, now=NOW,
    )

    assert len(emitted) == 1
    message, fingerprint, tags = alerts[0]
    assert message.startswith("abuse.tripwire single_model_concentration ")
    assert f"signals=single_model_concentration,models_used_1,{signal}" in message
    assert fingerprint == ["abuse-tripwire", "single_model_concentration"]
    assert tags["workspace_id"] == workspace


def test_concentration_with_a_shared_session_alerts_and_is_named_in_the_session_alert(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    alerts = _capture(monkeypatch)
    first = _workspace("a@example.com", first_topup=NOW - dt.timedelta(days=1))
    second = _workspace("b@example.com")
    reader = FakeReader(
        sessions=[_session("ses_pair", [first, second], max_spend=40 * USD)],
        spend=[_spend(first, total=40 * USD, top=40 * USD, models=1)],
    )

    assert len(tw.run_tripwire_sweep(reader, STORE, now=NOW)) == 2

    by_signal = {tags["abuse_signal"]: message for message, _, tags in alerts}
    assert f"{first}[single_model_concentration]" in by_signal["shared_session"]
    assert f"{second}[-]" in by_signal["shared_session"]
    assert "signals=single_model_concentration,models_used_1,shared_session " in by_signal["single_model_concentration"]


def test_uncorroborated_concentration_is_not_claimed_and_alerts_once_corroborated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    alerts = _capture(monkeypatch)
    workspace = _workspace("a@example.com", first_topup=NOW - dt.timedelta(days=1))
    other = _workspace("b@example.com")
    spend = [_spend(workspace, total=40 * USD, top=40 * USD, models=1)]

    assert tw.run_tripwire_sweep(FakeReader(spend=spend), STORE, now=NOW) == []
    reader = FakeReader(sessions=[_session("ses_later", [workspace, other], max_spend=40 * USD)], spend=spend)
    emitted = tw.run_tripwire_sweep(reader, STORE, now=NOW)

    assert {finding.tags["abuse_signal"] for finding in emitted} == {"shared_session", "single_model_concentration"}
    assert len(alerts) == 2


@pytest.mark.parametrize(("total", "top", "first_topup_days", "fires"), [
    (5 * USD, 4_750_000, 6.9, True),       # exactly 95 %, exactly the floor, inside the window
    (5 * USD, 4_749_999, 1, False),        # just under 95 %
    (4_999_999, 4_999_999, 1, False),      # just under the spend floor
    (50 * USD, 50 * USD, 7.1, False),      # established: first top-up outside the window
])
def test_concentration_thresholds(
    monkeypatch: pytest.MonkeyPatch, total: int, top: int, first_topup_days: float, fires: bool,
) -> None:
    alerts = _capture(monkeypatch)
    workspace = _workspace(
        "a@example.com",
        created=NOW - dt.timedelta(days=400),
        first_topup=NOW - dt.timedelta(days=first_topup_days),
        # A risk signal, so the thresholds alone decide whether it fires.
        github_created=NOW - dt.timedelta(days=400, seconds=20),
    )

    tw.run_tripwire_sweep(FakeReader(spend=[_spend(workspace, total=total, top=top, models=3)]), STORE, now=NOW)

    assert bool(alerts) is fires


def test_old_workspace_without_purchase_record_is_not_flagged(monkeypatch: pytest.MonkeyPatch) -> None:
    alerts = _capture(monkeypatch)
    workspace = _workspace(
        "a@example.com", created=NOW - dt.timedelta(days=90),
        # A risk signal, so only the missing first-week anchor keeps it quiet.
        github_created=NOW - dt.timedelta(days=90, seconds=20),
    )

    tw.run_tripwire_sweep(FakeReader(spend=[_spend(workspace, total=90 * USD, top=90 * USD, models=1)]), STORE, now=NOW)

    assert alerts == []


def test_already_paused_workspaces_do_not_alert(monkeypatch: pytest.MonkeyPatch) -> None:
    alerts = _capture(monkeypatch)
    a = _workspace("a@example.com", paused=True, first_topup=NOW - dt.timedelta(days=1))
    b = _workspace("b@example.com", paused=True)
    reader = FakeReader(
        sessions=[{"session_id": "ses_y", "workspace_ids": [a, b]}],
        spend=[_spend(a, total=40 * USD, top=40 * USD, models=1)],
    )

    assert tw.run_tripwire_sweep(reader, STORE, now=NOW) == []
    assert alerts == []


def test_payer_mismatch_only_reported_for_first_week_accounts(monkeypatch: pytest.MonkeyPatch) -> None:
    alerts = _capture(monkeypatch)
    old = _workspace("old@example.com", created=NOW - dt.timedelta(days=30), payer_matches=False)
    new = _workspace("new@example.com", created=NOW - dt.timedelta(days=1), payer_matches=False)

    tw.run_tripwire_sweep(FakeReader(sessions=[{"session_id": "s", "workspace_ids": [old, new]}]), STORE, now=NOW)

    assert f"{old}[-]" in alerts[0][0]
    assert f"{new}[paypal_payer_mismatch]" in alerts[0][0]


def test_sweep_cap_defers_rest_to_next_sweep(monkeypatch: pytest.MonkeyPatch) -> None:
    alerts = _capture(monkeypatch)
    monkeypatch.setattr(tw, "MAX_ALERTS_PER_SIGNAL", 2)
    workspaces = [_workspace(f"w{i}@example.com") for i in range(4)]
    sessions = [
        {"session_id": f"s{i}", "workspace_ids": [workspaces[i], workspaces[(i + 1) % 4]]} for i in range(3)
    ]

    assert len(tw.run_tripwire_sweep(FakeReader(sessions=sessions), STORE, now=NOW)) == 2
    assert any("deferred=1" in message for message, _, _ in alerts)
    alerts.clear()
    assert len(tw.run_tripwire_sweep(FakeReader(sessions=sessions), STORE, now=NOW)) == 1
    assert len(alerts) == 1  # the two already sent are not counted as deferred again


def test_the_per_signal_cap_fits_the_sentry_floodgate() -> None:
    # Past it an event is dropped after its claim, so it would never be sent.
    # Two sweeps can land in one rolling floodgate window.
    per_fingerprint = Settings(environment="test").sentry_floodgate_max_events_per_fingerprint  # type: ignore[call-arg]
    assert 2 * tw.MAX_ALERTS_PER_SIGNAL <= per_fingerprint


def test_hourly_entry_runs_once_per_hour_and_respects_switches() -> None:
    reader = FakeReader()
    enabled = Settings(environment="test")  # type: ignore[call-arg]

    assert tw.run_hourly_tripwire_sweep(enabled, STORE, reader=reader, now=NOW) == []
    assert tw.run_hourly_tripwire_sweep(enabled, STORE, reader=reader, now=NOW + dt.timedelta(minutes=30)) is None
    assert tw.run_hourly_tripwire_sweep(enabled, STORE, reader=reader, now=NOW + dt.timedelta(hours=1)) == []
    disabled = Settings(environment="test", abuse_tripwires_enabled=False)  # type: ignore[call-arg]
    assert tw.run_hourly_tripwire_sweep(disabled, STORE, reader=reader, now=NOW + dt.timedelta(hours=2)) is None
    # No ClickHouse reader configured: a no-op, not an error.
    assert tw.run_hourly_tripwire_sweep(enabled, STORE, now=NOW + dt.timedelta(hours=3)) is None


@pytest.mark.parametrize(("github_created", "signed_up", "new"), [
    ("2026-11-24T12:00:20Z", "2026-11-24T12:00:40Z", True),
    ("2026-11-23T12:00:41Z", "2026-11-24T12:00:40Z", True),
    ("2026-11-23T12:00:40Z", "2026-11-24T12:00:40Z", False),
    (None, "2026-11-24T12:00:40Z", False),
    ("garbage", "2026-11-24T12:00:40Z", False),
])
def test_github_account_was_new(github_created: str | None, signed_up: str, new: bool) -> None:
    assert tw.github_account_was_new(github_created, signed_up) is new


def test_a_new_github_signup_is_logged_and_never_alerts(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    alerts = _capture(monkeypatch)

    with caplog.at_level("INFO", logger=tw.__name__):
        assert tw.log_new_github_signup(workspace_id="ws-1", github_created_at=_iso(NOW - dt.timedelta(seconds=20)), now=NOW)
        assert not tw.log_new_github_signup(workspace_id="ws-2", github_created_at=_iso(NOW - dt.timedelta(days=3)), now=NOW)
        assert not tw.log_new_github_signup(workspace_id="ws-3", github_created_at=None, now=NOW)

    # It runs inside the signup, which a failing log handler must not stop.
    with broken_log(tw.__name__) as raised:
        assert tw.log_new_github_signup(workspace_id="ws-4", github_created_at=_iso(NOW), now=NOW)
    assert len(raised) == 1

    assert [(record.levelname, record.getMessage()) for record in caplog.records] == [
        ("INFO", "abuse.signal new_github_account workspace=ws-1 github_age_minutes=0"),
    ]
    assert alerts == []
    # It is context for other findings, so it has no Sentry issue of its own.
    assert "new_github_account" in tw.RISK_CONTEXT_SIGNALS
    assert "new_github_account" not in tw.ALERT_FINGERPRINTS


def test_parse_time_accepts_clickhouse_and_iso_forms() -> None:
    assert tw.parse_time("2026-11-25 12:00:00.000") == NOW
    assert tw.parse_time("2026-11-25T12:00:00Z") == NOW
    assert tw.parse_time(iso_now()) is not None
    assert tw.parse_time("") is None


def test_clickhouse_reads_bind_every_value_as_a_parameter() -> None:
    import httpx

    from trusted_router.operational_analytics import OperationalAnalyticsClient

    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"data": [{"workspace_id": "ws"}]})

    client = OperationalAnalyticsClient(
        base_url="http://clickhouse.invalid:8123", user="reader", password="pw",  # noqa: S106
        transport=httpx.MockTransport(handler),
    )
    start = "2026-11-18T12:00:00+00:00"

    assert client.shared_client_sessions(start_at=start, min_workspaces=1, limit=10) == [{"workspace_id": "ws"}]
    client.concentrated_model_spend(start_at=start, min_total_microdollars=5, min_share_basis_points=20_000, limit=10)

    sessions, spend = (dict(request.url.params) for request in seen)
    assert sessions["param_start_at"] == start
    assert sessions["param_min_workspaces"] == "2"  # never below two workspaces
    assert spend["param_min_share_bp"] == "10000"  # clamped to 100 %
    assert spend["param_min_total"] == "5"
    for request in seen:
        body = request.content.decode()
        assert start not in body
        assert "FROM activity_generations" in body
        assert "usage_type = 'Credits'" in body
    assert "max_workspace_microdollars" in seen[0].content.decode()
    # A cut list must be the same cut every time: alerts are claimed per workspace.
    assert "arraySlice(arraySort(groupUniqArray(workspace_id)), 1, 64)" in seen[0].content.decode()


def _session(session_id: str, workspace_ids: list[str], *, max_spend: int | str | None, app: str = "attested-gateway") -> dict[str, Any]:
    row: dict[str, Any] = {"session_id": session_id, "workspace_ids": workspace_ids, "app": app}
    if max_spend is not None:
        row["max_workspace_microdollars"] = max_spend  # ClickHouse JSON quotes Int64
    return row


def test_unfunded_session_is_a_starter_credit_farm_not_a_payment_ring(monkeypatch: pytest.MonkeyPatch) -> None:
    alerts = _capture(monkeypatch)
    farm = [_workspace(f"farm{i}@example.com") for i in range(6)]
    ring = [_workspace("r1@example.com"), _workspace("r2@example.com")]
    reader = FakeReader(sessions=[
        # Six fresh accounts in turn, each spending under its signup credit.
        _session("ses_farm", farm, max_spend="280000"),
        _session("ses_ring", ring, max_spend=str(90 * USD), app="Ring Client"),
    ])

    assert len(tw.run_tripwire_sweep(reader, STORE, now=NOW)) == 2

    by_signal = {tags["abuse_signal"]: (message, fingerprint, tags) for message, fingerprint, tags in alerts}
    message, fingerprint, tags = by_signal["starter_credit_farm"]
    assert message.startswith("abuse.tripwire starter_credit_farm ")
    assert "signals=starter_credit_farm" in message and "shared_session" not in message
    assert all(workspace in message for workspace in farm)
    assert fingerprint == ["abuse-tripwire", "starter_credit_farm"]
    assert tags["abuse_workspaces"] == "6" and tags["abuse_app"] == "attested-gateway"
    message, fingerprint, tags = by_signal["shared_session"]
    assert "signals=shared_session" in message and all(workspace in message for workspace in ring)
    assert fingerprint == ["abuse-tripwire", "shared_session"]


@pytest.mark.parametrize(("max_spend", "topup", "signal"), [
    (FUNDED_LINE, False, "starter_credit_farm"),  # at the line: unfunded
    (FUNDED_LINE + 1, False, "shared_session"),
    (0, True, "shared_session"),          # a top-up on record outweighs low spend
    (None, False, "shared_session"),      # a reader without spend keeps the ring alert
    ("garbage", False, "shared_session"),
])
def test_funded_classification(
    monkeypatch: pytest.MonkeyPatch, max_spend: int | str | None, topup: bool, signal: str,
) -> None:
    alerts = _capture(monkeypatch)
    a = _workspace("a@example.com", first_topup=NOW - dt.timedelta(days=1) if topup else None)
    others = [_workspace("b@example.com"), _workspace("c@example.com")]

    tw.run_tripwire_sweep(FakeReader(sessions=[_session("s", [a, *others], max_spend=max_spend)]), STORE, now=NOW)

    assert [tags["abuse_signal"] for _, _, tags in alerts] == [signal]


def _pair_sweep(members: list[str], hour: int, spend: int = 280_000) -> list[tw.Finding]:
    reader = FakeReader(sessions=[_session("ses_pair", members, max_spend=spend)])
    return tw.run_tripwire_sweep(reader, STORE, now=NOW + dt.timedelta(hours=hour))


def test_two_unfunded_accounts_wait_for_a_third(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    alerts = _capture(monkeypatch)
    pair = sorted([_workspace("p1@example.com"), _workspace("p2@example.com")])
    third = _workspace("p3@example.com")
    digest = tw._session_digest("ses_pair")

    with caplog.at_level("INFO", logger=tw.__name__):
        assert _pair_sweep(pair, 0) == [] and alerts == []
    assert f"unfunded_pair session={digest} ws={' '.join(pair)}" in caplog.text
    claims = [tw._set_claim(digest, "members", pair), *(f"session:{digest}:ws:{w}" for w in pair)]
    assert not any(STORE.webhook_event_recorded(tw.ALERT_CLAIM_SOURCE, claim) for claim in claims)
    # So the third account's alert names all three.
    assert len(_pair_sweep([*pair, third], 1)) == 1
    assert all(workspace in alerts[0][0] for workspace in (*pair, third))
    assert all(STORE.webhook_event_recorded(tw.ALERT_CLAIM_SOURCE, claim) for claim in claims[1:])


def test_a_skipped_pair_still_settles_an_old_count_claim(monkeypatch: pytest.MonkeyPatch) -> None:
    # Three accounts were reported by count and one has left the window. The
    # count must not also cover whoever joins the remaining two later.
    alerts = _capture(monkeypatch)
    pair = [_workspace("m1@example.com"), _workspace("m2@example.com")]
    joined = _workspace("m3@example.com")
    assert STORE.record_webhook_event_once(
        tw.ALERT_CLAIM_SOURCE, f"session:{tw._session_digest('ses_pair')}:3",
    )
    assert _pair_sweep(pair, 0) == [] and alerts == []
    assert len(_pair_sweep([*pair, joined], 1)) == 1


@pytest.mark.parametrize(("spend", "on_record", "signal"), [
    (1_000_000, False, None),
    (1_000_001, False, "shared_session"),
    (0, True, "shared_session"),  # a purchase on record alone makes the pair a ring
])
def test_a_funded_pair_alerts_at_two(
    monkeypatch: pytest.MonkeyPatch, spend: int, on_record: bool, signal: str | None,
) -> None:
    alerts = _capture(monkeypatch)
    paid = NOW - dt.timedelta(days=1) if on_record else None
    _pair_sweep([_workspace("u1@example.com", first_topup=paid), _workspace("u2@example.com")], 0, spend)
    assert [tags["abuse_signal"] for _, _, tags in alerts] == ([signal] if signal else [])


@pytest.mark.parametrize(("extra", "alerted"), [(0, 0), (1, 1)])
def test_the_ledger_limit_for_a_pair_is_the_largest_free_credit_granted(
    monkeypatch: pytest.MonkeyPatch, extra: int, alerted: int,
) -> None:
    # Accounts opened before the grant was cut still hold the larger amount.
    assert DEFAULT_SIGNUP_CREDIT_MICRODOLLARS <= MAX_SIGNUP_CREDIT_EVER_MICRODOLLARS
    alerts = _capture(monkeypatch)
    pair = [_workspace("e1@example.com"), _workspace("e2@example.com")]
    for workspace_id in pair:
        STORE.target.credit_money[workspace_id].total_credits_microdollars = 300_000 + extra
    _pair_sweep(pair, 0)
    assert len(alerts) == alerted


@pytest.mark.parametrize("why", ["paid", "paid and spent", "paused", "deleted", "ledger unreadable", "no ledger"])
def test_a_pair_that_may_have_paid_still_alerts(monkeypatch: pytest.MonkeyPatch, why: str) -> None:
    # No purchase on the acquisition record and little spend, as for a customer
    # who opted out of acquisition records or whose record could not be read.
    alerts = _capture(monkeypatch)
    pair = [_workspace("q1@example.com"), _workspace("q2@example.com", paused=why == "paused")]
    if why.startswith("paid"):
        assert STORE.credit_workspace_once(pair[1], USD, "payment-1")
        if why == "paid and spent":
            STORE.target.credit_money[pair[1]].total_usage_microdollars += USD
    elif why == "deleted":
        workspace = STORE.get_workspace(pair[1])
        assert workspace is not None
        workspace.deleted = True  # its ledger stays
    elif why == "ledger unreadable":
        def unreadable(*_args: Any, **_kwargs: Any) -> None:
            raise RuntimeError("store unavailable")

        monkeypatch.setattr(tw, "live_credit_summary", unreadable)
    elif why == "no ledger":
        monkeypatch.setattr(tw, "live_credit_summary", lambda *_a, **_k: None)

    assert len(_pair_sweep(pair, 0)) == 1
    assert [tags["abuse_signal"] for _, _, tags in alerts] == ["starter_credit_farm"]


def test_a_pair_with_an_account_this_sweep_just_paused_still_alerts(monkeypatch: pytest.MonkeyPatch) -> None:
    alerts = _capture(monkeypatch)
    latched, linked = _workspace("r1@example.com"), _workspace("r2@example.com")
    free = _workspace("r3@example.com")
    _latch(latched)
    reader = FakeReader(sessions=[
        _session("ses_ring", [latched, linked], max_spend=40 * USD),
        _session("ses_pair", [linked, free], max_spend=280_000),
    ])

    tw.run_tripwire_sweep(reader, STORE, now=NOW, auto_latch_linked=True)

    paused = STORE.get_workspace(linked)
    assert paused is not None and paused.billing_paused
    assert tw._session_digest("ses_pair") in [tags.get("abuse_session") for _, _, tags in alerts]


def test_a_broken_log_does_not_cost_the_sweep_its_other_findings(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    alerts = _capture(monkeypatch)
    pair = [_workspace("l1@example.com"), _workspace("l2@example.com")]
    farm = [_workspace(f"f{i}@example.com") for i in range(3)]
    reader = FakeReader(sessions=[
        _session("ses_pair", pair, max_spend=280_000), _session("ses_farm", farm, max_spend=280_000),
    ])

    def breaks_on_the_pair(record: logging.LogRecord) -> bool:
        if "unfunded_pair" in str(record.msg):
            raise RuntimeError("handler failed")
        return True

    monkeypatch.setattr(tw.log, "filters", [*tw.log.filters, breaks_on_the_pair])
    monkeypatch.setattr(tw, "MAX_FAILED_FINDINGS", 1)
    with caplog.at_level("INFO", logger=tw.__name__):
        tw.run_tripwire_sweep(reader, STORE, now=NOW)
    assert [tags["abuse_session"] for _, _, tags in alerts] == [tw._session_digest("ses_farm")]


def test_each_signal_type_is_one_sentry_issue(monkeypatch: pytest.MonkeyPatch) -> None:
    alerts = _capture(monkeypatch)
    monkeypatch.setattr(tw, "MAX_ALERTS_PER_SIGNAL", 2)
    workspaces = [_workspace(f"w{i}@example.com", first_topup=NOW - dt.timedelta(days=1)) for i in range(4)]
    reader = FakeReader(
        sessions=[
            _session("s1", workspaces[:2], max_spend=40 * USD),
            _session("s2", workspaces[2:], max_spend=40 * USD),
        ],
        spend=[_spend(w, total=40 * USD, top=40 * USD, models=1) for w in workspaces[:2]],
    )

    assert len(tw.run_tripwire_sweep(reader, STORE, now=NOW)) == 4

    fingerprints = {tuple(fingerprint) for _, fingerprint, _ in alerts}
    assert fingerprints == {
        ("abuse-tripwire", "shared_session"), ("abuse-tripwire", "single_model_concentration"),
    }
    # The operator still sees which workspaces each event is about.
    assert {tags.get("workspace_id") for _, _, tags in alerts if tags["abuse_signal"] != "shared_session"} == set(workspaces[:2])
    assert len({tags["abuse_session"] for _, _, tags in alerts if tags["abuse_signal"] == "shared_session"}) == 2


def test_farms_never_take_the_payment_ring_alert(monkeypatch: pytest.MonkeyPatch) -> None:
    alerts = _capture(monkeypatch)
    farm = [_workspace(f"f{i}@example.com") for i in range(3)]
    ring = [_workspace("r1@example.com"), _workspace("r2@example.com")]
    reader = FakeReader(sessions=[
        _session("farm1", farm, max_spend=0), _session("farm2", farm, max_spend=0),
        _session("ring", ring, max_spend=50 * USD),
    ])

    tw.run_tripwire_sweep(reader, STORE, now=NOW)

    assert alerts[0][2]["abuse_signal"] == "shared_session"
    assert any("deferred=1" in message for message, _, _ in alerts)


def test_shared_fingerprint_does_not_collapse_findings_inside_alerts_once(monkeypatch: pytest.MonkeyPatch) -> None:
    from trusted_router.synthetic.alerts import alerts_once

    monkeypatch.setattr(tw, "MAX_ALERTS_PER_SIGNAL", 2)
    claimed: set[tuple[str, ...]] = set()

    def claim(key: list[str]) -> bool:
        if tuple(key) in claimed:
            return False
        claimed.add(tuple(key))
        return True

    workspaces = [_workspace(f"w{i}@example.com") for i in range(4)]
    reader = FakeReader(sessions=[
        _session("s1", workspaces[:2], max_spend=40 * USD), _session("s2", workspaces[2:], max_spend=40 * USD),
    ])
    with alerts_once(claim):
        assert len(tw.run_tripwire_sweep(reader, STORE, now=NOW)) == 2

    assert len(claimed) == 2
    assert all(key[:3] == ("abuse-tripwire", "shared_session", key[2]) and key[2].startswith("session:") for key in claimed)


# --- links to a latched workspace ----------------------------------------------


def _latch(workspace_id: str) -> None:
    assert STORE.record_workspace_abuse_and_demote(
        workspace_id, abuse_ref=f"ops:{workspace_id}", operator_identity="ops", reason="dispute",
    )


def _signals(alerts: list[tuple[str, list[str], dict[str, str]]]) -> list[str]:
    return [tags["abuse_signal"] for _, _, tags in alerts]


def test_latching_a_member_alerts_once_for_its_unpaused_partner(monkeypatch: pytest.MonkeyPatch) -> None:
    alerts = _capture(monkeypatch)
    a, b = _workspace("a@example.com"), _workspace("b@example.com")
    reader = FakeReader(sessions=[_session("ses_x", [a, b], max_spend=40 * USD)])
    tw.run_tripwire_sweep(reader, STORE, now=NOW)
    assert _signals(alerts) == ["shared_session"]

    _latch(a)
    tw.run_tripwire_sweep(reader, STORE, now=NOW)
    tw.run_tripwire_sweep(reader, STORE, now=NOW)

    assert _signals(alerts) == ["shared_session", "linked_to_latched"]
    message, fingerprint, _ = alerts[1]
    assert message.endswith(f"linked_to_latched={b}")
    assert fingerprint == ["abuse-tripwire", "linked_to_latched"]
    workspace = STORE.get_workspace(b)
    assert workspace is not None and not workspace.billing_paused  # names it, never pauses it


def test_a_new_ring_with_a_latched_member_is_one_alert(monkeypatch: pytest.MonkeyPatch) -> None:
    alerts = _capture(monkeypatch)
    a, b, c = (_workspace(f"{name}@example.com") for name in "abc")
    _latch(a)
    reader = FakeReader(sessions=[_session("ses_x", [a, b], max_spend=40 * USD)])
    tw.run_tripwire_sweep(reader, STORE, now=NOW)
    assert _signals(alerts) == ["linked_to_latched"]

    reader.sessions = [_session("ses_x", [a, b, c], max_spend=40 * USD)]
    tw.run_tripwire_sweep(reader, STORE, now=NOW)

    assert _signals(alerts) == ["linked_to_latched", "linked_to_latched"]


def test_a_different_partner_of_a_latched_member_alerts_at_the_same_size(monkeypatch: pytest.MonkeyPatch) -> None:
    alerts = _capture(monkeypatch)
    latched, b, c = (_workspace(f"{name}@example.com") for name in "abc")
    _latch(latched)
    reader = FakeReader(sessions=[_session("ses_x", [latched, b], max_spend=40 * USD)])
    tw.run_tripwire_sweep(reader, STORE, now=NOW)

    reader.sessions = [_session("ses_x", [latched, c], max_spend=40 * USD)]
    tw.run_tripwire_sweep(reader, STORE, now=NOW)
    tw.run_tripwire_sweep(reader, STORE, now=NOW)

    assert [message.rsplit("linked_to_latched=", 1)[1] for message, _, _ in alerts] == [b, c]
    assert _signals(alerts) == ["linked_to_latched"] * 2


def test_replacing_a_member_alerts_and_losing_one_does_not(monkeypatch: pytest.MonkeyPatch) -> None:
    alerts = _capture(monkeypatch)
    a, b, c, d = (_workspace(f"{name}@example.com") for name in "abcd")
    reader = FakeReader(sessions=[_session("ses_x", [a, b, c], max_spend=40 * USD)])
    tw.run_tripwire_sweep(reader, STORE, now=NOW)

    reader.sessions = [_session("ses_x", [a, b], max_spend=40 * USD)]
    assert tw.run_tripwire_sweep(reader, STORE, now=NOW) == []
    reader.sessions = [_session("ses_x", [a, b, d], max_spend=40 * USD)]
    assert len(tw.run_tripwire_sweep(reader, STORE, now=NOW)) == 1

    assert d in alerts[-1][0]


def test_lookback_finds_a_partner_outside_the_short_window(monkeypatch: pytest.MonkeyPatch) -> None:
    alerts = _capture(monkeypatch)
    latched, partner = _workspace("a@example.com"), _workspace("b@example.com")
    _latch(latched)
    reader = FakeReader()
    reader.lookback = [_session("ses_old", [latched, partner], max_spend=40 * USD)]

    assert len(tw.run_tripwire_sweep(reader, STORE, now=NOW)) == 1
    assert tw.run_tripwire_sweep(reader, STORE, now=NOW) == []

    assert _signals(alerts) == ["linked_to_latched"]
    starts = [kwargs["start_at"] for name, kwargs in reader.calls if name == "sessions"]
    assert starts[:2] == [(NOW - dt.timedelta(days=days)).isoformat() for days in (7, 30)]


def test_lookback_is_quiet_without_a_latched_member_or_funding(monkeypatch: pytest.MonkeyPatch) -> None:
    alerts = _capture(monkeypatch)
    a, b, c, d = (_workspace(f"{name}@example.com") for name in "abcd")
    _latch(c)
    reader = FakeReader()
    reader.lookback = [
        _session("ses_unlatched", [a, b], max_spend=40 * USD),
        _session("ses_unfunded", [c, d], max_spend=0),
    ]
    assert tw.run_tripwire_sweep(reader, STORE, now=NOW) == []
    assert alerts == []

    _latch(a)  # the same rows were read: one pause is all that was missing
    tw.run_tripwire_sweep(reader, STORE, now=NOW)
    assert _signals(alerts) == ["linked_to_latched"]


def test_lookback_never_latches_automatically(monkeypatch: pytest.MonkeyPatch) -> None:
    alerts = _capture(monkeypatch)
    latched, partner = _workspace("a@example.com"), _workspace("b@example.com")
    _latch(latched)
    reader = FakeReader()
    reader.lookback = [_session("ses_old", [latched, partner], max_spend=40 * USD)]

    tw.run_tripwire_sweep(reader, STORE, now=NOW, auto_latch_linked=True)

    assert _signals(alerts) == ["linked_to_latched"]
    workspace = STORE.get_workspace(partner)
    assert workspace is not None and not workspace.billing_paused


@pytest.mark.parametrize("failure", ["read", "store"])
def test_failed_lookback_keeps_the_short_window_checks(
    monkeypatch: pytest.MonkeyPatch, failure: str,
) -> None:
    alerts = _capture(monkeypatch)
    a, b, c, old = (_workspace(f"{name}@example.com") for name in "abcd")
    _latch(a)
    reader = FakeReader(sessions=[
        _session("ses_linked", [a, b], max_spend=40 * USD), _session("ses_plain", [b, c], max_spend=40 * USD),
    ])
    reader.lookback = [_session("ses_old", [a, old], max_spend=40 * USD)]
    if failure == "read":
        reader.lookback = RuntimeError("clickhouse timeout")
    real = tw.store_workspace_context
    asked: list[str] = []

    def flaky(store: Any, workspace_id: str) -> tw.WorkspaceContext:
        asked.append(workspace_id)
        if workspace_id == old:
            raise RuntimeError("store unavailable")
        return real(store, workspace_id)

    monkeypatch.setattr(tw, "store_workspace_context", flaky)

    tw.run_tripwire_sweep(reader, STORE, now=NOW)

    assert len(reader.calls) == 3  # the long read was attempted
    assert (old in asked) is (failure == "store")
    assert _signals(alerts) == ["linked_to_latched", "shared_session"]


def test_lookback_row_over_the_read_budget_does_not_hide_a_recent_link(monkeypatch: pytest.MonkeyPatch) -> None:
    alerts = _capture(monkeypatch)
    monkeypatch.setattr(tw, "LINKED_LOOKBACK_MAX_WORKSPACES", 1)
    a, b, c, d = (_workspace(f"{name}@example.com") for name in "abcd")
    _latch(a)
    reader = FakeReader(sessions=[_session("ses_x", [a, b], max_spend=40 * USD)])
    reader.lookback = [_session("ses_x", [a, b, c, d], max_spend=40 * USD)]

    tw.run_tripwire_sweep(reader, STORE, now=NOW)

    assert _signals(alerts) == ["linked_to_latched"]
    assert alerts[0][0].endswith(f"linked_to_latched={b}")


def test_lookback_store_reads_are_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    _capture(monkeypatch)
    monkeypatch.setattr(tw, "LINKED_LOOKBACK_MAX_WORKSPACES", 4)
    workspaces = [_workspace(f"w{i}@example.com") for i in range(8)]
    read: list[str] = []
    real = tw.store_workspace_context

    def counting(store: Any, workspace_id: str) -> tw.WorkspaceContext:
        read.append(workspace_id)
        return real(store, workspace_id)

    monkeypatch.setattr(tw, "store_workspace_context", counting)
    reader = FakeReader()
    reader.lookback = [
        _session(f"s{i}", workspaces[i : i + 2], max_spend=40 * USD) for i in range(0, 8, 2)
    ]

    tw.run_tripwire_sweep(reader, STORE, now=NOW)

    assert len(read) == len(set(read)) == 4

    # Over the budget, later sweeps start further along: nothing is never read.
    for hour in range(1, 4):
        later = NOW + dt.timedelta(hours=hour)
        rows = reader.lookback
        tw._lookback_sessions(reader_of(rows), {}, lambda w: counting(STORE, w), set(), later)
    assert set(read) == set(workspaces)


def reader_of(rows: Any) -> FakeReader:
    return FakeReader(sessions=rows)


def _reported_by_count(session_id: str, *sizes: int) -> None:
    """The claim the sweep wrote before claims were per workspace."""
    for size in sizes:
        assert STORE.record_webhook_event_once(tw.ALERT_CLAIM_SOURCE, f"session:{tw._session_digest(session_id)}:{size}")


def test_first_deploy_does_not_repeat_sessions_already_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    alerts = _capture(monkeypatch)
    workspaces = [_workspace(f"w{i}@example.com") for i in range(31)]
    sessions = [_session(f"s{i}", workspaces[i : i + 2], max_spend=40 * USD) for i in range(28)]
    for i in range(28):
        _reported_by_count(f"s{i}", 2)
    # Reported at three members; one has since left every window.
    _reported_by_count("shrunk", 3)
    reader = FakeReader(sessions=[*sessions, _session("shrunk", workspaces[28:30], max_spend=40 * USD)])

    assert tw.run_tripwire_sweep(reader, STORE, now=NOW) == []
    assert alerts == []  # nothing deferred to a later hour either
    shrunk = f"session:{tw._session_digest('shrunk')}:2"
    assert not STORE.webhook_event_recorded(tw.ALERT_CLAIM_SOURCE, shrunk)  # no alert, so no count claim

    # Covered, not blinded: a same-size change of members is still news.
    reader.sessions[0] = _session("s0", [workspaces[0], workspaces[30]], max_spend=40 * USD)
    assert len(tw.run_tripwire_sweep(reader, STORE, now=NOW)) == 1
    assert workspaces[30] in alerts[0][0]


def test_first_deploy_still_reports_a_session_that_grew(monkeypatch: pytest.MonkeyPatch) -> None:
    alerts = _capture(monkeypatch)
    workspaces = [_workspace(f"w{i}@example.com") for i in range(3)]
    _reported_by_count("ses_x", 2)

    tw.run_tripwire_sweep(FakeReader(sessions=[_session("ses_x", workspaces, max_spend=40 * USD)]), STORE, now=NOW)

    assert _signals(alerts) == ["shared_session"]


def test_first_deploy_spreads_links_already_present_over_sweeps(monkeypatch: pytest.MonkeyPatch) -> None:
    alerts = _capture(monkeypatch)
    latched = _workspace("latched@example.com")
    _latch(latched)
    partners = [_workspace(f"w{i}@example.com") for i in range(3)]
    reader = FakeReader(sessions=[
        _session(f"s{i}", [latched, w], max_spend=40 * USD) for i, w in enumerate(partners)
    ])
    for i in range(3):
        _reported_by_count(f"s{i}", 2)

    for _ in range(5):
        tw.run_tripwire_sweep(reader, STORE, now=NOW)

    links = [message for message, _, tags in alerts if tags.get("abuse_signal") == "linked_to_latched"]
    assert [message.rsplit("=", 1)[1] for message in links] == partners[::-1]  # oldest first, none lost
    assert all(f"{latched}[already_paused,abuse_latched]" in message for message in links)
    waiting = [message.partition("waiting=")[2] for message, _, tags in alerts if "abuse_signal" not in tags]
    assert waiting == [
        f"linked_to_latched:{partners[1]} linked_to_latched:{partners[0]}", f"linked_to_latched:{partners[0]}",
    ]


def test_a_deferred_link_is_not_also_sent_as_a_plain_ring(monkeypatch: pytest.MonkeyPatch) -> None:
    alerts = _capture(monkeypatch)
    latched, b, c, d = (_workspace(f"{name}@example.com") for name in "abcd")
    _latch(latched)
    reader = FakeReader(sessions=[
        _session("s1", [latched, b], max_spend=40 * USD), _session("s2", [latched, c], max_spend=40 * USD),
    ])
    # The long window holds one more partner, so its candidates differ from the short one's.
    reader.lookback = [_session("s1", [latched, b, d], max_spend=40 * USD), reader.sessions[1]]

    for _ in range(4):
        tw.run_tripwire_sweep(reader, STORE, now=NOW)

    assert [tags.get("abuse_signal", "deferred") for _, _, tags in alerts] == [
        "linked_to_latched", "deferred", "linked_to_latched",
    ]
    assert "deferred=1 " in alerts[1][0]


class _FailingStore:
    """Fails each claim call whose key contains ``part``."""

    def __init__(self, part: str) -> None:
        self.part = part

    def record_webhook_event_once(self, source: str, key: str) -> bool:
        if self.part in key:
            raise RuntimeError("store unavailable")
        return STORE.record_webhook_event_once(source, key)

    def webhook_event_recorded(self, source: str, key: str) -> bool:
        if self.part in key:
            raise RuntimeError("store unavailable")
        return STORE.webhook_event_recorded(source, key)

    def __getattr__(self, name: str) -> Any:
        return getattr(STORE, name)


def test_a_failed_finding_costs_neither_the_others_nor_itself(monkeypatch: pytest.MonkeyPatch) -> None:
    alerts = _capture(monkeypatch)
    latched, partner, c, d = (_workspace(f"{name}@example.com") for name in "abcd")
    _latch(latched)
    reader = FakeReader(sessions=[
        _session("ses_linked", [latched, partner], max_spend=40 * USD), _session("ses_plain", [c, d], max_spend=40 * USD),
    ])

    tw.run_tripwire_sweep(reader, _FailingStore(f"session:{tw._session_digest('ses_linked')}"), now=NOW)
    assert _signals(alerts) == ["shared_session"]

    tw.run_tripwire_sweep(reader, STORE, now=NOW)
    assert _signals(alerts) == ["shared_session", "linked_to_latched"]


def test_a_claim_written_but_not_acknowledged_still_sends_the_alert(monkeypatch: pytest.MonkeyPatch) -> None:
    alerts = _capture(monkeypatch)
    latched, b, c = (_workspace(f"{name}@example.com") for name in "abc")
    _latch(latched)
    reader = FakeReader(sessions=[_session("ses_x", [latched, b, c], max_spend=40 * USD)])

    class LostAcknowledgement(_FailingStore):
        def webhook_event_recorded(self, source: str, key: str) -> bool:
            return STORE.webhook_event_recorded(source, key)

        def record_webhook_event_once(self, source: str, key: str) -> bool:
            STORE.record_webhook_event_once(source, key)
            raise RuntimeError("deadline exceeded")

    tw.run_tripwire_sweep(reader, LostAcknowledgement(""), now=NOW)
    tw.run_tripwire_sweep(reader, STORE, now=NOW)

    assert _signals(alerts) == ["linked_to_latched"]


def test_a_claim_that_fails_halfway_is_one_alert_that_sweep(monkeypatch: pytest.MonkeyPatch) -> None:
    alerts = _capture(monkeypatch)
    latched, b, c = (_workspace(f"{name}@example.com") for name in "abc")
    _latch(latched)
    reader = FakeReader(sessions=[_session("ses_x", [latched, b, c], max_spend=40 * USD)])

    class FailsOnMemberWrites(_FailingStore):
        def webhook_event_recorded(self, source: str, key: str) -> bool:
            return STORE.webhook_event_recorded(source, key)

        def record_webhook_event_once(self, source: str, key: str) -> bool:
            if ":members:" in key or ":ws:" in key:
                raise RuntimeError("store unavailable")
            return STORE.record_webhook_event_once(source, key)

    tw.run_tripwire_sweep(reader, FailsOnMemberWrites(""), now=NOW)
    assert _signals(alerts) == ["linked_to_latched"]
    digest = tw._session_digest("ses_x")
    # The claims after the failed ones were still made.
    assert STORE.webhook_event_recorded(tw.ALERT_CLAIM_SOURCE, f"session:{digest}:3")


def test_a_failed_migration_marker_does_not_hold_back_a_new_session(monkeypatch: pytest.MonkeyPatch) -> None:
    alerts = _capture(monkeypatch)
    pair = [_workspace("a@example.com"), _workspace("b@example.com")]
    reader = FakeReader(sessions=[_session("ses_x", pair, max_spend=40 * USD)])

    class FailsOnMarker(_FailingStore):
        def webhook_event_recorded(self, source: str, key: str) -> bool:
            return STORE.webhook_event_recorded(source, key)

    tw.run_tripwire_sweep(reader, FailsOnMarker(":per-workspace"), now=NOW)

    assert _signals(alerts) == ["shared_session"]


def test_a_failed_marker_does_not_turn_our_own_count_into_an_old_report(monkeypatch: pytest.MonkeyPatch) -> None:
    alerts = _capture(monkeypatch)
    latched, b, c = (_workspace(f"{name}@example.com") for name in "abc")
    _latch(latched)

    class FailsOnMarker(_FailingStore):
        def webhook_event_recorded(self, source: str, key: str) -> bool:
            return STORE.webhook_event_recorded(source, key)

    reader = FakeReader(sessions=[_session("ses_x", [latched, b], max_spend=40 * USD)])
    tw.run_tripwire_sweep(reader, FailsOnMarker(":per-workspace"), now=NOW)
    reader.sessions = [_session("ses_x", [b, c], max_spend=40 * USD)]  # same size, new member
    tw.run_tripwire_sweep(reader, STORE, now=NOW)

    assert _signals(alerts) == ["linked_to_latched", "shared_session"]


def test_a_finding_another_sweep_claims_first_is_not_sent(monkeypatch: pytest.MonkeyPatch) -> None:
    alerts = _capture(monkeypatch)
    pair = [_workspace("a@example.com"), _workspace("b@example.com")]

    class Raced(_FailingStore):
        """Nothing is claimed when read; everything is by the time of the write."""

        def webhook_event_recorded(self, source: str, key: str) -> bool:
            return False

        def record_webhook_event_once(self, source: str, key: str) -> bool:
            return False

    reader = FakeReader(sessions=[_session("ses_x", pair, max_spend=40 * USD)])
    assert tw.run_tripwire_sweep(reader, Raced(""), now=NOW) == []
    assert alerts == []


@pytest.mark.parametrize("count", [1, 7, 14, 35])
def test_a_slow_lookback_reaches_every_session_in_turn(monkeypatch: pytest.MonkeyPatch, count: int) -> None:
    clock = 0.0
    reached: set[str] = set()

    def slow(workspace_id: str) -> tw.WorkspaceContext:
        nonlocal clock
        clock += tw.LINKED_LOOKBACK_MAX_SECONDS  # time for one session a sweep
        reached.add(workspace_id)
        return tw.WorkspaceContext(workspace_id=workspace_id)

    monkeypatch.setattr(tw, "_clock", lambda: clock)
    reader = reader_of([_session(f"s{i}", [f"a{i}", f"b{i}"], max_spend=40 * USD) for i in range(count)])
    for hour in range(count):
        tw._lookback_sessions(reader, {}, slow, set(), NOW + dt.timedelta(hours=hour))

    assert len(reached) == 2 * count


def test_the_lookback_takes_far_more_sessions_than_the_short_window(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    class LimitedReader(FakeReader):
        def shared_client_sessions(self, **kwargs: Any) -> list[dict[str, Any]]:
            return super().shared_client_sessions(**kwargs)[: kwargs["limit"]]

    alerts = _capture(monkeypatch)
    latched, partner = _workspace("a@example.com"), _workspace("b@example.com")
    _latch(latched)
    real = tw.store_workspace_context

    def context(store: Any, workspace_id: str) -> tw.WorkspaceContext:
        return real(store, workspace_id) if "-" in workspace_id else tw.WorkspaceContext(workspace_id=workspace_id)

    monkeypatch.setattr(tw, "store_workspace_context", context)
    newer = [_session(f"s{i}", [f"a{i}", f"b{i}"], max_spend=40 * USD) for i in range(2 * tw.QUERY_LIMIT)]
    reader = LimitedReader()
    reader.lookback = [*newer, _session("oldest", [latched, partner], max_spend=40 * USD)]

    # About 250 pairs fit in one sweep, so five reach all 1,001.
    for hour in range(5):
        found = tw._lookback_sessions(
            reader, {}, lambda w: context(STORE, w), set(), NOW + dt.timedelta(hours=hour),
        )
        for finding in tw.linked_findings(found):
            alerts.append((finding.message, finding.fingerprint, finding.tags))
    assert _signals(alerts) == ["linked_to_latched"]
    assert partner in alerts[0][0]
    assert "lookback_query_limit_reached" not in caplog.text

    monkeypatch.setattr(tw, "LINKED_LOOKBACK_QUERY_LIMIT", 10)
    tw._lookback_sessions(reader, {}, lambda w: context(STORE, w), set(), NOW)
    assert "lookback_query_limit_reached" in caplog.text


def test_a_slow_query_does_not_use_up_the_lookback_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = 0.0
    reached: list[str] = []

    class SlowReader(FakeReader):
        def shared_client_sessions(self, **kwargs: Any) -> list[dict[str, Any]]:
            nonlocal clock
            clock += 2 * tw.LINKED_LOOKBACK_MAX_SECONDS
            return super().shared_client_sessions(**kwargs)

    def context(workspace_id: str) -> tw.WorkspaceContext:
        reached.append(workspace_id)
        return tw.WorkspaceContext(workspace_id=workspace_id)

    monkeypatch.setattr(tw, "_clock", lambda: clock)
    reader = SlowReader(sessions=[_session("ses_x", ["a", "b"], max_spend=40 * USD)])
    tw._lookback_sessions(reader, {}, context, set(), NOW)

    assert reached == ["a", "b"]


def test_the_alert_goes_out_before_the_bookkeeping_claims() -> None:
    pair = [_workspace("a@example.com"), _workspace("b@example.com")]
    reader = FakeReader(sessions=[_session("ses_x", pair, max_spend=40 * USD)])
    member = f"session:{tw._session_digest('ses_x')}:ws:{pair[0]}"
    claimed_at_send: list[bool] = []

    def emit(finding: tw.Finding) -> bool:
        claimed_at_send.append(STORE.webhook_event_recorded(tw.ALERT_CLAIM_SOURCE, member))
        assert STORE.webhook_event_recorded(tw.ALERT_CLAIM_SOURCE, finding.claim_key)
        return True

    tw.run_tripwire_sweep(reader, STORE, now=NOW, emit=emit)

    assert claimed_at_send == [False]
    assert STORE.webhook_event_recorded(tw.ALERT_CLAIM_SOURCE, member)


def test_a_stuck_sweep_does_not_hold_the_monitor_tick(monkeypatch: pytest.MonkeyPatch) -> None:
    from trusted_router.routes.internal import synthetic

    release, finished = threading.Event(), threading.Event()

    def stuck(*_args: Any) -> None:
        release.wait()
        finished.set()

    monkeypatch.setattr(synthetic, "run_hourly_tripwire_sweep", stuck)
    monkeypatch.setattr(synthetic, "ABUSE_SWEEP_WAIT_SECONDS", 0)

    async def tick() -> None:
        try:
            await synthetic._abuse_tripwire_pass(Settings(environment="test"))  # type: ignore[call-arg]
            assert not finished.is_set()  # the tick moved on first
        finally:
            release.set()
        # Only this loop's: the set is the module's, and other tests tick it too.
        loop = asyncio.get_running_loop()
        await asyncio.gather(*(task for task in synthetic._ABUSE_SWEEPS if task.get_loop() is loop))
        assert finished.is_set()  # and the sweep still completed

    asyncio.run(tick())


def test_a_slow_lookback_gives_up_at_its_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    _capture(monkeypatch)
    now = 0.0
    asked: list[str] = []

    def slow(_store: Any, workspace_id: str) -> tw.WorkspaceContext:
        nonlocal now
        now += tw.LINKED_LOOKBACK_MAX_SECONDS / 4
        asked.append(workspace_id)
        return tw.WorkspaceContext(workspace_id=workspace_id)

    monkeypatch.setattr(tw, "_clock", lambda: now)
    monkeypatch.setattr(tw, "store_workspace_context", slow)
    reader = FakeReader()
    reader.lookback = [_session(f"s{i}", [f"a{i}", f"b{i}"], max_spend=40 * USD) for i in range(20)]

    tw.run_tripwire_sweep(reader, STORE, now=NOW)

    assert len(asked) == 6  # the session that crosses the deadline is the last


def test_the_oldest_link_goes_out_first_wherever_the_reads_start(monkeypatch: pytest.MonkeyPatch) -> None:
    _capture(monkeypatch)
    latched = _workspace("latched@example.com")
    _latch(latched)
    partners = [_workspace(f"w{i}@example.com") for i in range(3)]
    rows = [_session(f"s{i}", [latched, w], max_spend=40 * USD) for i, w in enumerate(partners)]

    for hour in range(3):  # a different starting session each hour
        found = tw._lookback_sessions(
            reader_of(rows), {}, lambda w: tw.store_workspace_context(STORE, w), set(), NOW + dt.timedelta(hours=hour),
        )
        assert [finding.latch_candidates for finding in found] == [(w,) for w in partners[::-1]]


def test_failing_lookback_reads_stop_early(monkeypatch: pytest.MonkeyPatch) -> None:
    _capture(monkeypatch)
    asked: list[str] = []

    def failing(_store: Any, workspace_id: str) -> tw.WorkspaceContext:
        asked.append(workspace_id)
        raise RuntimeError("store unavailable")

    monkeypatch.setattr(tw, "store_workspace_context", failing)
    reader = FakeReader()
    reader.lookback = [_session(f"s{i}", [f"a{i}", f"b{i}"], max_spend=40 * USD) for i in range(20)]

    assert tw.run_tripwire_sweep(reader, STORE, now=NOW) == []
    assert len(asked) == tw.MAX_FAILED_FINDINGS


def test_the_count_claim_lookup_is_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    _capture(monkeypatch)
    pair = [_workspace("a@example.com"), _workspace("b@example.com")]
    asked: list[str] = []

    class Counting(_FailingStore):
        def record_webhook_event_once(self, source: str, key: str) -> bool:
            return STORE.record_webhook_event_once(source, key)

        def webhook_event_recorded(self, source: str, key: str) -> bool:
            asked.append(key.rsplit(":", 1)[1])
            return STORE.webhook_event_recorded(source, key)

    tw.run_tripwire_sweep(FakeReader(sessions=[_session("ses_x", pair, max_spend=40 * USD)]), Counting(""), now=NOW)

    assert [key for key in asked if len(key) < 3] == ["2", "3", "4", "5", "6"]


def test_a_store_outage_stops_the_sweep_early(monkeypatch: pytest.MonkeyPatch) -> None:
    _capture(monkeypatch)
    pair = [_workspace("a@example.com"), _workspace("b@example.com")]
    asked: list[str] = []

    class Down(_FailingStore):
        def webhook_event_recorded(self, source: str, key: str) -> bool:
            asked.append(key)
            raise RuntimeError("store unavailable")

    reader = FakeReader(sessions=[_session(f"s{i}", pair, max_spend=40 * USD) for i in range(20)])
    assert tw.run_tripwire_sweep(reader, Down(""), now=NOW) == []
    assert len(asked) == tw.MAX_FAILED_FINDINGS


def test_an_unchanged_sweep_writes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    _capture(monkeypatch)
    workspaces = [_workspace(f"w{i}@example.com") for i in range(4)]
    _latch(workspaces[0])
    store = STORE
    reader = FakeReader(sessions=[_session("ses_x", workspaces, max_spend=40 * USD)])
    tw.run_tripwire_sweep(reader, store, now=NOW)

    class ReadOnly:
        def __init__(self) -> None:
            self.reads = self.writes = 0

        def __getattr__(self, name: str) -> Any:
            self.writes += name == "record_webhook_event_once"
            self.reads += name == "webhook_event_recorded"
            return getattr(store, name)

    quiet = ReadOnly()
    assert tw.run_tripwire_sweep(reader, quiet, now=NOW) == []
    assert quiet.writes == 0
    assert 0 < quiet.reads <= 6  # per session, not per workspace in it


def test_old_replica_stays_quiet_about_what_the_new_sweep_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    _capture(monkeypatch)
    workspaces = [_workspace(f"w{i}@example.com") for i in range(3)]
    tw.run_tripwire_sweep(FakeReader(sessions=[_session("ses_x", workspaces, max_spend=40 * USD)]), STORE, now=NOW)

    digest = tw._session_digest("ses_x")
    assert STORE.webhook_event_recorded(tw.ALERT_CLAIM_SOURCE, f"session:{digest}:3")
    assert not STORE.webhook_event_recorded(tw.ALERT_CLAIM_SOURCE, f"session:{digest}:2")  # only what was sent
