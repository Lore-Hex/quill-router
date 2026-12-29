from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from trusted_router import provider_lifecycle
from trusted_router.catalog_data import ModelEndpoint
from trusted_router.catalog_registry import MODEL_ENDPOINTS
from trusted_router.config import Settings
from trusted_router.services import retirement_notices

# DeepInfra's 2026-12-29 notice deprecates tencent/Hy4-flash on
# 2027-01-05 at 02:20 UTC and then redirects it to Hy4.1-flash, which is
# different weights: TR retires the route and only quotes the successor.
_CUTOFF = datetime(2027, 1, 5, 2, 20, tzinfo=UTC)
_BEFORE = _CUTOFF - timedelta(seconds=1)
_MODEL = "tencent/hy4-flash"
_NATIVE = "tencent/Hy4-flash"
_SUCCESSOR = "tencent/hy4.1-flash"


def _live_routes(at: datetime) -> set[tuple[str, str]]:
    return {
        (endpoint.provider, endpoint.model_id) for endpoint in MODEL_ENDPOINTS.values()
        if not provider_lifecycle.provider_model_retired(
            endpoint.provider, endpoint.model_id, endpoint.upstream_id, at=at,
        )
    }


def test_entry_is_exact_and_quotes_the_successor() -> None:
    (entry,) = [
        entry for entry in provider_lifecycle.provider_retirements()
        if entry.provider == "deepinfra" and entry.effective_at == _CUTOFF
    ]
    assert provider_lifecycle.DEEPINFRA_HY4_FLASH_RETIREMENT_AT == _CUTOFF
    assert entry.model_ids == {_MODEL}
    assert entry.upstream_ids == {_NATIVE}
    assert entry.replacement_model_ids == (_SUCCESSOR,)


def test_route_serves_before_the_cutoff_and_retires_at_it() -> None:
    retired = provider_lifecycle.provider_model_retired
    assert not retired("deepinfra", _MODEL, _NATIVE, at=_BEFORE)
    assert retired("deepinfra", _MODEL, _NATIVE, at=_CUTOFF)
    # The provider's own id retires too, whatever TR model id carries it.
    assert retired("deepinfra", "fixture/other-id", _NATIVE, at=_CUTOFF)


def test_the_successor_route_stays() -> None:
    assert not provider_lifecycle.provider_model_retired(
        "deepinfra", _SUCCESSOR, "tencent/Hy4.1-flash", at=_CUTOFF,
    )


def test_only_the_named_deepinfra_route_retires() -> None:
    # Clock-independent: the catalog may already have dropped DeepInfra's row.
    named = {("deepinfra", _MODEL)}
    newly_retired = {
        route for route in _live_routes(_BEFORE) - _live_routes(_CUTOFF)
        if route[0] == "deepinfra" or route[1] == _MODEL
    }
    assert newly_retired <= named
    assert not _live_routes(_CUTOFF) & named


def test_the_notice_tells_no_store_users_to_act(monkeypatch: pytest.MonkeyPatch) -> None:
    # DeepInfra is the only host that promises not to store requests.
    (entry,) = [
        entry for entry in provider_lifecycle.provider_retirements()
        if entry.provider == "deepinfra" and entry.effective_at == _CUTOFF
    ]
    routes = {
        provider: ModelEndpoint(f"{_MODEL}@{provider}/prepaid", _MODEL, provider, "Credits", native)
        for provider, native in (("deepinfra", _NATIVE), ("novita", _MODEL))
    }
    monkeypatch.setattr(retirement_notices, "MODEL_ENDPOINTS", routes)
    impact = retirement_notices.route_impact(entry, _MODEL, now=_BEFORE)
    assert impact.needs_action
    assert impact.privacy_losses == ('no-store (provider.min_privacy="no_store")',)
    # Another no-store host left: nobody has to act.
    routes["together"] = ModelEndpoint(f"{_MODEL}@together/prepaid", _MODEL, "together", "Credits", _MODEL)
    impact = retirement_notices.route_impact(entry, _MODEL, now=_BEFORE)
    assert not impact.needs_action


@pytest.mark.parametrize(("impact", "subject"), [
    (retirement_notices.RouteImpact(("novita (Credits)",), ('no-store (provider.min_privacy="no_store")',), ()),
     "Check your privacy settings: 1 model you use will lose a private route"),
    (retirement_notices.RouteImpact((), (), ()), "Action needed: 1 model you use will stop working"),
    (retirement_notices.RouteImpact(("novita (Credits)",), (), ()),
     "Upcoming TrustedRouter route changes (no action needed)"),
], ids=["privacy-only", "stops", "nothing"])
def test_the_subject_says_what_happens(
    impact: retirement_notices.RouteImpact, subject: str,
) -> None:
    notice = retirement_notices.RouteNotice("r", "deepinfra", _MODEL, _CUTOFF, impact)
    message = retirement_notices.build_retirement_notice_email(
        Settings(), recipient="a@example.com", workspace_id="w", notices=[notice],
    )
    assert message.subject == subject


def test_the_subject_counts_only_the_models_that_stop() -> None:
    loses = retirement_notices.RouteImpact(("novita (Credits)",), ('no-store (provider.min_privacy="no_store")',), ())
    stops = retirement_notices.RouteImpact((), (), ())
    message = retirement_notices.build_retirement_notice_email(
        Settings(), recipient="a@example.com", workspace_id="w", notices=[
            retirement_notices.RouteNotice("r1", "deepinfra", _MODEL, _CUTOFF, loses),
            retirement_notices.RouteNotice("r2", "deepinfra", "fixture/other", _CUTOFF, stops),
        ],
    )
    assert message.subject == "Action needed: 1 model you use will stop working"
    assert _MODEL in message.text_body and "last no-store route" in message.text_body
    # The caveat is in the notice itself, not only in the no-action section.
    for body in (message.text_body, message.html_body):
        assert "when your provider and credential settings allow them." in body
        assert "Requests restricted to DeepInfra will fail." in body
