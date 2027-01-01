# ruff: noqa: F811 - shared fixtures
"""The edge ticket wire, one literal fixture read by Python and by the Go edge.

fastpath/testdata/edge_ticket_wire_v1.json holds the body the edge posts to the
sign-only route and the two answers the edge accepts. The Go edge's
TestEdgeTicketWireFixture (fastpath/internal/edge/ticket_test.go) marshals its
request type to the same request and parses the same answers, so a field one
side renames, adds or drops fails on that side's own tests.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from tests.test_fastpath_edge_async_ticket import (  # noqa: F401
    NOW,
    TOKEN,
    _no_process_settings,
    client,
    facts,
    settings,
)
from trusted_router.billing_snapshot import canonical_hash
from trusted_router.config import Settings
from trusted_router.routes.internal import fastpath_async_ticket as route
from trusted_router.services import async_settle as service

FIXTURE = Path(__file__).resolve().parents[1] / "fastpath" / "testdata" / "edge_ticket_wire_v1.json"
WIRE = json.loads(FIXTURE.read_text(encoding="utf-8"))
# The edge's own check of a ticket's form (compactTicket in ticket.go).
COMPACT = re.compile(r"^[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+$")


def test_the_request_is_exactly_the_routes_model():
    body = route.EdgeTicketRequest.model_validate(WIRE["request"])
    assert body.model_dump() == WIRE["request"]
    assert list(route.EdgeTicketRequest.model_fields) == list(WIRE["request"])


def test_the_fixture_prices_the_facts_the_route_tests_use(facts):
    request = WIRE["request"]
    assert request["candidate_endpoint_ids"] == [facts.candidate.id]
    assert request["priced_at"] == NOW
    assert request["billing_snapshot_hash"] == canonical_hash(facts.snapshot)


def test_the_route_answers_the_fixture_request_in_the_issued_shape(client):
    response = client.post(route.PATH, content=json.dumps(WIRE["request"]),
                           headers={"X-Trustedrouter-Internal-Token": TOKEN, "Content-Type": "application/json"})
    assert response.status_code == 200
    answer = response.json()
    assert list(answer) == list(WIRE["issued"])
    assert answer["async_eligible"] is WIRE["issued"]["async_eligible"] is True
    assert answer["settlement_status_url"] == WIRE["issued"]["settlement_status_url"]
    assert COMPACT.fullmatch(answer["settlement_ticket"])
    assert COMPACT.fullmatch(WIRE["issued"]["settlement_ticket"])


def test_an_answer_says_that_the_settle_may_have_an_activity_only_when_it_may(facts, monkeypatch):
    body = route.EdgeTicketRequest.model_validate(WIRE["request"])

    def answer(**changes):
        return service.edge_ticket(body=body, settings=settings(**changes), runtime=facts.runtime, typed=True, now=NOW)

    on, off = answer(async_settle_activity=True), answer(async_settle_activity=False)
    # It is the one member that is added, and no part of the ticket.
    assert WIRE["issued_activity"] == {**WIRE["issued"], "settlement_activity": True}
    assert off == {**WIRE["issued"], "settlement_ticket": off["settlement_ticket"]}
    assert on == {**off, "settlement_activity": True} and on["settlement_activity"] is WIRE["issued_activity"]["settlement_activity"] is True
    assert on["async_eligible"] is off["async_eligible"] is WIRE["issued"]["async_eligible"]
    assert list(on) == list(WIRE["issued_activity"]) and list(off) == list(WIRE["issued"])
    # Without word of how the drain does, the ticket isn't eligible, and permits it too.
    facts.runtime.admission.health = None
    on, off = answer(async_settle_activity=True), answer(async_settle_activity=False)
    assert on == {**off, "settlement_activity": True} and on["settlement_activity"] is True and list(on) == list(WIRE["issued_activity"])
    assert on["async_eligible"] is off["async_eligible"] is False and list(off) == list(WIRE["issued"])
    assert answer(async_settle_activity=True, fastpath_edge_async_ticket_workspaces="ws_other") == WIRE["declined"]
    monkeypatch.setenv("TR_ASYNC_SETTLE_ACTIVITY", "true")
    assert Settings(_env_file=None, environment="test").async_settle_activity is True
    monkeypatch.delenv("TR_ASYNC_SETTLE_ACTIVITY")
    assert Settings(_env_file=None, environment="test").async_settle_activity is False


def test_a_refusal_is_the_declined_answer(facts):
    body = route.EdgeTicketRequest.model_validate(WIRE["request"])
    refused = service.edge_ticket(body=body, settings=settings(fastpath_edge_async_ticket_workspaces="ws_other"),
                                  runtime=facts.runtime, typed=True, now=NOW)
    assert refused == WIRE["declined"]


def test_decide_wire_model_and_signing(facts):
    body = route.EdgeTicketRequest.model_validate(WIRE["decide_request"])
    assert body.model_dump() == WIRE["decide_request"]
    result = service.edge_ticket(body=body, settings=settings(async_settle_decide_route=True),
                                 runtime=facts.runtime, typed=True, now=NOW)
    assert result["async_eligible"] is True
    from trusted_router.async_settle_ticket import verify_lookup_ticket
    claims = verify_lookup_ticket(result["settlement_ticket"], [facts.runtime.signer.trusted], NOW)
    assert claims.route_type == "decide" and claims.streamed is False


def test_decide_off_refuses_before_signing(facts, caplog):
    import logging
    caplog.set_level(logging.INFO, logger="trusted_router.async_settle_timing")
    body = route.EdgeTicketRequest.model_validate(WIRE["decide_request"])
    assert service.edge_ticket(body=body, settings=settings(async_settle_decide_route=False),
                               runtime=facts.runtime, typed=True, now=NOW) == WIRE["declined"]
    facts.runtime.signer.sign.assert_not_called()
    assert "reason=decide_route_off" in caplog.text


def test_streamed_decide_has_the_local_422(client):
    response = client.post(route.PATH, json={**WIRE["decide_request"], "streamed": True},
                           headers={"X-Trustedrouter-Internal-Token": TOKEN})
    assert response.status_code == 422
    assert response.json() == {"detail": "Invalid request body"}
    assert response.headers["cache-control"] == "no-store"
