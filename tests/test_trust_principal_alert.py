from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from tests.test_payment_logging_never_interrupts import broken_log
from trusted_router.services import trust_recovery
from trusted_router.storage_models import AdverseTrustResult


def _store(*causes: str) -> Mock:
    return Mock(get_workspace=Mock(return_value=SimpleNamespace(billing_pause_causes=list(causes))))


@pytest.fixture
def notify(monkeypatch: pytest.MonkeyPatch) -> Mock:
    alert = Mock(return_value=True)
    monkeypatch.setattr(trust_recovery, "ops_alert", alert)
    return alert


def _loss(workspace_id: str = "workspace", outcome: str = "applied") -> AdverseTrustResult:
    return AdverseTrustResult(outcome, workspace_id, 200_000_000, 195_210_000, 4_790_000)


def test_reconciliation_only_pages_for_applied_shortfall(notify: Mock) -> None:
    store = _store("principal_recovery")
    for outcome in ("applied", "replay", "replay", "stale", "illegal"):
        result = _loss(outcome=outcome)
        assert trust_recovery.alert_unrecovered_principal(result, store) is (outcome == "applied")
    # A recovered reversal reads nothing: most reversals end here.
    store.get_workspace.reset_mock()
    assert not trust_recovery.alert_unrecovered_principal(AdverseTrustResult("applied", "workspace"), store)
    store.get_workspace.assert_not_called()
    notify.assert_called_once_with(
        "trust.unrecovered_principal workspace_id=workspace unrecovered_micro=4790000",
        fingerprint=["trust.unrecovered_principal", "workspace"],
        tags={"workspace_id": "workspace"},
    )


def test_losses_in_different_workspaces_never_share_an_event_limit(notify: Mock) -> None:
    # The floodgate counts events per fingerprint, so one shared by every
    # workspace would drop the fourth loss of an hour.
    for index in range(5):
        assert trust_recovery.alert_unrecovered_principal(_loss(f"ws-{index}"), _store())
    assert len({tuple(call.kwargs["fingerprint"]) for call in notify.call_args_list}) == 5


def test_a_workspace_already_paused_for_abuse_is_logged_not_paged(
    notify: Mock, caplog: pytest.LogCaptureFixture,
) -> None:
    store = _store("abuse", "principal_recovery")
    assert trust_recovery.alert_unrecovered_principal(_loss(), store) is False
    store.get_workspace.assert_called_once_with("workspace")
    notify.assert_not_called()
    assert "unrecovered_micro=4790000 paused_for_abuse=true" in caplog.text


@pytest.mark.parametrize("store", [
    Mock(get_workspace=Mock(side_effect=RuntimeError("store down"))),
    Mock(get_workspace=Mock(return_value=None)),
])
def test_an_unknown_pause_still_pages(notify: Mock, store: Mock) -> None:
    assert trust_recovery.alert_unrecovered_principal(_loss(), store) is True
    notify.assert_called_once()


def test_a_failing_log_handler_never_costs_the_page(notify: Mock) -> None:
    unreadable = Mock(get_workspace=Mock(side_effect=RuntimeError("store down")))
    with broken_log(trust_recovery.__name__) as raised:
        assert trust_recovery.alert_unrecovered_principal(_loss(), unreadable) is True
        notify.assert_called_once()
        assert trust_recovery.alert_unrecovered_principal(_loss(), _store("abuse")) is False
    assert len(raised) == 2
