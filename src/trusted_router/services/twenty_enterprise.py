"""Adds the visitor behind an enterprise request to the Twenty CRM, with a tag.

It runs after the enterprise inbox has the request and the visitor has the
document, so it can fail without losing either. The inbox stays the record: a
failure is logged, without the address, and the entry can be made by hand.
"""

from __future__ import annotations

import logging
import threading
from typing import Any

import httpx

from trusted_router.safe_logging import safe_log

log = logging.getLogger(__name__)

API = "https://api.twenty.com/graphql"
#: The multi-select field on Twenty's People that holds the tags.
FIELD = "nyteEnterpriseRequestTags"
TAGS = {"brochure": "BUYER_DECK", "security": "SECURITY_PACK"}
FIND = """query Match($filter: PersonFilterInput!) {
  people(first: 2, filter: $filter) {
    edges { node { id updatedAt emails { primaryEmail additionalEmails } nyteEnterpriseRequestTags } }
  }
}"""
CREATE = """mutation Add($data: PersonCreateInput!) {
  createPerson(data: $data) { id nyteEnterpriseRequestTags }
}"""
UPDATE = """mutation Tag($filter: PersonFilterInput!, $data: PersonUpdateInput!) {
  updatePeople(filter: $filter, data: $data) { id nyteEnterpriseRequestTags }
}"""


#: Calls run on the threads that also send mail and serve files. However slow
#: Twenty is, it holds this many of them at most.
_SLOTS = threading.BoundedSemaphore(4)
#: What a request for the other document, or an edit, made at the same moment
#: looks like: the contact exists by now, or has changed. Worth a second look.
_CONFLICTS = frozenset({"rejected", "contact_changed"})


class CrmError(RuntimeError):
    """Safe to log: names what failed, never the contact, a reply or the key."""


def _graphql(client: httpx.Client, query: str, **variables: Any) -> dict[str, Any]:
    response = client.post(API, json={"query": query, "variables": variables})
    if response.status_code != 200:
        raise CrmError(f"http_{response.status_code}")
    value = response.json()
    if value.get("errors") or not isinstance(value.get("data"), dict):
        raise CrmError("rejected")
    data: dict[str, Any] = value["data"]
    return data


def _tag_contact(client: httpx.Client, email: str, tag: str) -> None:
    """One look and at most one write. Raises unless the tag is known to be there."""

    literal = email.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    found = _graphql(client, FIND, filter={"or": [
        {"emails": {"primaryEmail": {"ilike": literal}}},
        {"emails": {"additionalEmails": {"ilike": f'%"{literal}"%'}}},
    ]})["people"]["edges"]
    if len(found) > 1:
        raise CrmError("several_contacts")
    if not found:
        made = _graphql(client, CREATE, data={"emails": {"primaryEmail": email}, FIELD: [tag]})["createPerson"]
        if tag not in (made[FIELD] or []):
            raise CrmError("tag_not_stored")
        return
    person = found[0]["node"]
    addresses = [person["emails"]["primaryEmail"], *(person["emails"]["additionalEmails"] or [])]
    if email.casefold() not in {address.casefold() for address in addresses if address}:
        raise CrmError("address_mismatch")
    tags = person[FIELD] or []
    if tag in tags:
        return
    # The field is written whole, so only onto the version that was read: an
    # edit made meanwhile keeps its tags.
    changed = _graphql(
        client, UPDATE,
        filter={"id": {"eq": person["id"]}, "updatedAt": {"eq": person["updatedAt"]}},
        data={FIELD: [*tags, tag]},
    )["updatePeople"]
    if len(changed) != 1 or tag not in (changed[0][FIELD] or []):
        raise CrmError("contact_changed")


def record_enterprise_request(
    email: str, resource: str, *, api_key: str, transport: httpx.BaseTransport | None = None,
) -> bool:
    """Tag the visitor in Twenty. Never raises, and never logs the address."""

    try:
        if not _SLOTS.acquire(blocking=False):
            raise CrmError("busy")
        try:
            with httpx.Client(
                headers={"Authorization": f"Bearer {api_key.strip()}"},
                follow_redirects=False, trust_env=False, timeout=10, transport=transport,
            ) as client:
                try:
                    _tag_contact(client, email, TAGS[resource])
                except CrmError as exc:
                    if str(exc) not in _CONFLICTS:
                        raise
                    _tag_contact(client, email, TAGS[resource])
        finally:
            _SLOTS.release()
        return True
    except Exception as exc:  # noqa: BLE001 - a background task; the inbox has the request
        reason = str(exc) if isinstance(exc, CrmError) else type(exc).__name__
        safe_log(log, logging.ERROR, "enterprise_brief.crm_unavailable reason=%s", reason)
        return False
