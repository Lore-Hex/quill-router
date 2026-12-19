from types import SimpleNamespace
from unittest.mock import Mock

import pytest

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
        fingerprint=["trust.unrecovered_principal"],
        tags={"workspace_id": "workspace"},
    )


def test_every_loss_is_an_event_in_one_issue(notify: Mock) -> None:
    for workspace_id in ("one", "two"):
        assert trust_recovery.alert_unrecovered_principal(_loss(workspace_id), _store())
    fingerprints = [call.kwargs["fingerprint"] for call in notify.call_args_list]
    assert fingerprints == [["trust.unrecovered_principal"]] * 2
    assert [call.kwargs["tags"]["workspace_id"] for call in notify.call_args_list] == ["one", "two"]


def test_a_workspace_already_paused_for_abuse_is_logged_not_paged(
    notify: Mock, caplog: pytest.LogCaptureFixture,
) -> None:
    store = _store("abuse", "principal_recovery")
    assert trust_recovery.alert_unrecovered_principal(_loss(), store) is False
    notify.assert_not_called()
    assert "unrecovered_micro=4790000 paused_for_abuse=true" in caplog.text


@pytest.mark.parametrize("store", [
    Mock(get_workspace=Mock(side_effect=RuntimeError("store down"))),
    Mock(get_workspace=Mock(return_value=None)),
])
def test_an_unknown_pause_still_pages(notify: Mock, store: Mock) -> None:
    assert trust_recovery.alert_unrecovered_principal(_loss(), store) is True
    notify.assert_called_once()
