from __future__ import annotations

import pytest

from scripts.axiom_growth import alerts


@pytest.mark.parametrize("value", [None, "", " , ", "ops", "ops@", "ops@example", "a@example.com,b"])
def test_recipients_refuse_a_missing_or_malformed_list(monkeypatch, value):
    if value is None:
        monkeypatch.delenv("AXIOM_ALERT_EMAILS", raising=False)
    else:
        monkeypatch.setenv("AXIOM_ALERT_EMAILS", value)
    with pytest.raises(SystemExit):
        alerts.recipients()


def test_recipients_come_from_the_environment(monkeypatch):
    monkeypatch.setenv("AXIOM_ALERT_EMAILS", " a@example.com, b@example.org ")
    assert alerts.recipients() == ["a@example.com", "b@example.org"]


def _api(notifiers, calls):
    def api(method, path, body=None):
        calls.append((method, path))
        if (method, path) == ("GET", "/v2/notifiers"):
            return notifiers
        if (method, path) == ("GET", "/v2/monitors"):
            return []
        return {"id": "m1", "name": alerts.NAME}
    return api


def test_an_existing_notifier_with_other_recipients_refuses(monkeypatch):
    monkeypatch.setenv("AXIOM_ALERT_EMAILS", "a@example.com")
    calls: list[tuple[str, str]] = []
    existing = [{"id": "n1", "name": alerts.NAME, "properties": {"email": {"emails": ["old@example.com"]}}}]
    monkeypatch.setattr(alerts, "api", _api(existing, calls))
    with pytest.raises(SystemExit, match="other recipients"):
        alerts.main()
    assert ("POST", "/v2/monitors") not in calls


def test_an_existing_notifier_with_the_same_recipients_is_reused(monkeypatch, capsys):
    monkeypatch.setenv("AXIOM_ALERT_EMAILS", "A@example.com")
    calls: list[tuple[str, str]] = []
    existing = [{"id": "n1", "name": alerts.NAME, "properties": {"email": {"emails": ["a@example.com"]}}}]
    monkeypatch.setattr(alerts, "api", _api(existing, calls))
    alerts.main()
    assert ("POST", "/v2/notifiers") not in calls
    assert ("POST", "/v2/monitors") in calls
