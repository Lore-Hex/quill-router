"""Enterprise requests reach Twenty after, and never instead of, the lead and the document."""

from __future__ import annotations

import json
import logging
import re
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from trusted_router.config import Settings
from trusted_router.main import create_app
from trusted_router.routes import public as public_routes
from trusted_router.services import twenty_enterprise as crm
from trusted_router.services.email import EmailMessage

EMAIL = "Ada_L@example.org"
FIELD = crm.FIELD


class Twenty:
    """People as Twenty keeps them: addresses are unique, whole-field writes, filtered updates."""

    def __init__(self, *people: dict[str, Any]) -> None:
        self.people = list(people)
        self.calls: list[str] = []
        self.headers: list[httpx.Headers] = []
        self.before: dict[str, Callable[[], None]] = {}
        self.fail: list[httpx.Response] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.url == crm.API
        self.headers.append(request.headers)
        body = json.loads(request.content)
        name = {crm.FIND: "find", crm.CREATE: "create", crm.UPDATE: "update"}[body["query"]]
        self.calls.append(name)
        self.before.pop(name, lambda: None)()
        if self.fail:
            return self.fail.pop(0)
        return getattr(self, name)(body["variables"])

    @staticmethod
    def data(**value: Any) -> httpx.Response:
        return httpx.Response(200, json={"data": value})

    def find(self, variables: dict[str, Any]) -> httpx.Response:
        primary, additional = variables["filter"]["or"]
        exact = primary["emails"]["primaryEmail"]["ilike"]
        assert additional == {"emails": {"additionalEmails": {"ilike": f'%"{exact}"%'}}}
        wanted = exact.replace("\\", "").casefold()
        found = [p for p in self.people if wanted in map(str.casefold, self.addresses(p))]
        return self.data(people={"edges": [{"node": p} for p in found[:2]]})

    def create(self, variables: dict[str, Any]) -> httpx.Response:
        new = variables["data"]
        assert set(new) == {"emails", FIELD}
        if any(new["emails"]["primaryEmail"] in self.addresses(p) for p in self.people):
            return httpx.Response(200, json={"errors": [{"message": f"duplicate {EMAIL}"}], "data": None})
        self.people.append(person(new["emails"]["primaryEmail"], new[FIELD]))
        return self.data(createPerson=self.people[-1])

    def update(self, variables: dict[str, Any]) -> httpx.Response:
        where, new = variables["filter"], variables["data"]
        assert set(new) == {FIELD}
        hit = [p for p in self.people
               if {"id": {"eq": p["id"]}, "updatedAt": {"eq": p["updatedAt"]}} == where]
        for p in hit:
            p.update(new, updatedAt=p["updatedAt"] + "+")
        return self.data(updatePeople=hit)

    @staticmethod
    def addresses(p: dict[str, Any]) -> list[str]:
        return [p["emails"]["primaryEmail"], *(p["emails"]["additionalEmails"] or [])]

    def tag(self, resource: str = "brochure") -> bool:
        return crm.record_enterprise_request(
            EMAIL, resource, api_key="example-key", transport=httpx.MockTransport(self),
        )


def person(primary: str, tags: list[str] | None, *more: str) -> dict[str, Any]:
    return {"id": f"id-{primary}", "updatedAt": "v1", FIELD: tags,
            "emails": {"primaryEmail": primary, "additionalEmails": list(more) or None}}


def test_a_new_visitor_becomes_one_contact_with_a_tag_per_document() -> None:
    twenty = Twenty()
    assert twenty.tag("brochure") and twenty.tag("security") and twenty.tag("brochure")
    assert [(p["emails"]["primaryEmail"], p[FIELD]) for p in twenty.people] == [
        (EMAIL, ["BUYER_DECK", "SECURITY_PACK"])
    ]
    assert twenty.calls == ["find", "create", "find", "update", "find"]
    assert {h["authorization"] for h in twenty.headers} == {"Bearer example-key"}


def test_a_known_contact_is_found_by_any_address_and_keeps_its_other_tags() -> None:
    twenty = Twenty(person("work@example.org", ["VIP"], EMAIL.lower()), person("adaXl@example.org", None))
    assert twenty.tag()
    assert [p[FIELD] for p in twenty.people] == [["VIP", "BUYER_DECK"], None]


def test_an_address_is_matched_literally() -> None:
    """`_` is a wildcard to Twenty's filter; without the escape it would match a stranger."""

    seen: list[Any] = []

    def reply(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content)["variables"])
        return Twenty.data(people={"edges": [{"node": person("adaXl@example.org", None)}]})

    assert not crm.record_enterprise_request(
        EMAIL, "brochure", api_key="k", transport=httpx.MockTransport(reply))
    assert seen[0]["filter"]["or"][0] == {"emails": {"primaryEmail": {"ilike": r"Ada\_L@example.org"}}}
    assert all("data" not in variables for variables in seen), "a stranger was written to"


def test_both_documents_asked_for_at_once_end_in_one_contact_with_both_tags() -> None:
    twenty = Twenty()
    twenty.before["create"] = lambda: twenty.people.append(person(EMAIL, ["SECURITY_PACK"]))
    assert twenty.tag("brochure")
    assert [p[FIELD] for p in twenty.people] == [["SECURITY_PACK", "BUYER_DECK"]]


def test_an_edit_made_meanwhile_keeps_its_tags() -> None:
    twenty = Twenty(person(EMAIL, ["VIP"]))
    twenty.before["update"] = lambda: twenty.people[0].update(
        {FIELD: ["VIP", "MET_IN_PERSON"], "updatedAt": "v2"})
    assert twenty.tag()
    assert twenty.people[0][FIELD] == ["VIP", "MET_IN_PERSON", "BUYER_DECK"]


@pytest.mark.parametrize(("status", "body", "reason"), [
    (403, {}, "http_403"),
    (200, {"errors": [{"message": f"no field for {EMAIL}"}]}, "rejected"),
    (200, {"data": {"people": {"edges": [{"node": person(EMAIL, None)}] * 2}}}, "several_contacts"),
    (200, {"data": {"people": None}}, "TypeError"),
])
def test_a_failure_is_logged_without_the_address_or_the_key(
    caplog: pytest.LogCaptureFixture, status: int, body: dict[str, Any], reason: str,
) -> None:
    twenty = Twenty()
    twenty.fail = [httpx.Response(status, json=body) for _ in range(2)]
    with caplog.at_level(logging.DEBUG):
        assert not twenty.tag()
    # Only a conflict is worth a second look.
    assert twenty.calls == ["find"] * (2 if reason == "rejected" else 1)
    [record] = [r for r in caplog.records if r.name == crm.log.name]
    assert record.levelno == logging.ERROR
    assert record.getMessage() == f"enterprise_brief.crm_unavailable reason={reason}"
    assert not record.exc_info
    assert EMAIL not in caplog.text and "example-key" not in caplog.text


def test_a_slow_crm_holds_only_its_own_few_threads() -> None:
    twenty = Twenty()
    nested: list[bool] = []

    def during() -> None:
        # Every call that is waiting for Twenty when the next one starts.
        if len(twenty.calls) < 10:
            twenty.before["find"] = during
            nested.append(twenty.tag())

    twenty.before["find"] = during
    assert twenty.tag()
    assert twenty.calls.count("find") == 4 and nested == [False, True, True, True]
    assert twenty.tag("security"), "a slot was not given back"


def test_a_key_stored_with_a_newline_still_works() -> None:
    twenty = Twenty()
    assert crm.record_enterprise_request(
        EMAIL, "brochure", api_key="example-key\n", transport=httpx.MockTransport(twenty))
    assert twenty.headers[0]["authorization"] == "Bearer example-key"


@pytest.fixture
def mail(monkeypatch: pytest.MonkeyPatch) -> list[EmailMessage]:
    public_routes._INQUIRY_HITS.clear()
    public_routes._INQUIRY_GLOBAL_HITS.clear()
    sent: list[EmailMessage] = []

    class Mail:
        def send(self, message: EmailMessage) -> bool:
            sent.append(message)
            return "refused" not in str(message.reply_to)

    monkeypatch.setattr(public_routes, "get_email_service", lambda _: Mail())
    return sent


def site(settings: Settings, events: list[str]) -> TestClient:
    """The app, noting when the last byte of a response has been handed over."""

    app = create_app(settings, init_observability=False)

    async def noted(scope: Any, receive: Any, send: Any) -> None:
        async def note(message: Any) -> None:
            await send(message)
            if message["type"] == "http.response.body" and not message.get("more_body"):
                events.append("document sent")

        await app(scope, receive, note if scope["type"] == "http" else send)

    return TestClient(noted)


@pytest.mark.parametrize("resource", ["brochure", "security"])
def test_the_crm_comes_after_the_lead_and_the_document(
    test_settings: Settings, monkeypatch: pytest.MonkeyPatch, mail: list[EmailMessage], resource: str,
) -> None:
    events: list[str] = []
    monkeypatch.setattr(
        public_routes, "record_enterprise_request",
        lambda email, what, *, api_key: events.append(f"crm {email} {what} {api_key} after {len(mail)} mail"),
    )
    on = test_settings.model_copy(update={"twenty_enterprise_enabled": True, "twenty_api_key": "k"})
    client = site(on, events)

    assert client.post("/token-exchange/brief", json={"email": EMAIL, "resource": resource}).status_code == 200
    assert events == ["document sent", f"crm {EMAIL} {resource} k after 1 mail"]


@pytest.mark.parametrize(("update", "form", "status"), [
    ({}, {"email": EMAIL}, 200),
    ({"twenty_enterprise_enabled": False}, {"email": EMAIL}, 200),
    ({"twenty_enterprise_enabled": True}, {"email": EMAIL, "website": "bot"}, 200),
    ({"twenty_enterprise_enabled": True}, {"email": "not an address"}, 422),
    ({"twenty_enterprise_enabled": True}, {"email": "refused@example.org"}, 503),
])
def test_nothing_goes_to_the_crm_while_off_or_without_a_delivered_document(
    test_settings: Settings, monkeypatch: pytest.MonkeyPatch, mail: list[EmailMessage],
    update: dict[str, Any], form: dict[str, str], status: int,
) -> None:
    calls: list[Any] = []
    monkeypatch.setattr(public_routes, "record_enterprise_request", lambda *a, **k: calls.append(a))
    client = site(test_settings.model_copy(update={"twenty_api_key": "k"} | update), [])
    assert client.post("/token-exchange/brief", json=form).status_code == status
    assert calls == []


@pytest.mark.parametrize("key", [None, "", " \n"])
def test_it_cannot_be_switched_on_without_a_key(key: str | None) -> None:
    with pytest.raises(ValueError, match="TR_TWENTY_API_KEY"):
        Settings(environment="test", twenty_enterprise_enabled=True, twenty_api_key=key)


def test_the_key_is_not_in_a_printed_configuration() -> None:
    assert "example-key" not in repr(Settings(environment="test", twenty_api_key="example-key"))


@pytest.mark.parametrize("switch", ["false", "true"])
def test_a_deploy_gives_out_the_key_only_while_the_crm_is_on(switch: str) -> None:
    rollout = (Path(__file__).parents[1] / "scripts/deploy/rollout.sh").read_text()
    committed = re.search(r"^TR_TWENTY_ENTERPRISE_ENABLED=(?:true|false)\n(case .*?^esac\n)", rollout, re.M | re.S)
    assert committed
    script = f"""
SECRET_ENVS=(); REMOVE_SECRET_ENVS=()
add_secret_env_if_exists() {{ SECRET_ENVS+=("$1=$2"); }}
TR_TWENTY_ENTERPRISE_ENABLED={switch}
{committed[1]}
echo "bound: ${{SECRET_ENVS[*]-}} removed: ${{REMOVE_SECRET_ENVS[*]-}}"
"""
    done = subprocess.run(  # noqa: S603 - the deploy script's own lines
        ["/bin/bash", "-euc", script], capture_output=True, text=True, check=True)
    assert done.stdout.strip() == {
        "false": "bound:  removed: TR_TWENTY_API_KEY",
        "true": "bound: TR_TWENTY_API_KEY=trustedrouter-twenty-api-key removed:",
    }[switch]
    assert '"TR_TWENTY_ENTERPRISE_ENABLED=${TR_TWENTY_ENTERPRISE_ENABLED}"' in rollout


def test_the_runbook_names_what_the_code_uses() -> None:
    text = (Path(__file__).parents[1] / "docs/enterprise-requests-crm.md").read_text()
    for name in (FIELD, *crm.TAGS.values(), "TWENTY_API_KEY", "TR_TWENTY_ENTERPRISE_ENABLED"):
        assert name in text
