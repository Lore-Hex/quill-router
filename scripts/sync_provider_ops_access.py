"""Reconcile viewer grants for the existing operations account on the canonical portal."""

from __future__ import annotations

import argparse
import hashlib
import os
import re
from collections.abc import Iterable
from typing import Any

import httpx
from email_validator import EmailNotValidError, validate_email

from trusted_router.job_exit import run_job
from trusted_router.storage_gcp import SpannerStore
from trusted_router.storage_models import ProviderAccessGrant, User

EMAIL_ENV = "TR_PROVIDER_OPS_EMAIL"
# Pin the verified principal as well as the primary email: do not follow a recycled address.
USER_ID_SHA256 = "fdb07eadcf1084857cdf1b2758d3e2ff1d6fed54e4480fc05aab5c6aa7b818c1"
DATABASE = ("quill-cloud-proxy", "trusted-router-nam6", "trusted-router")
CATALOG = "https://trustedrouter.com/v1/providers"


def ops_email() -> str:
    """The operations account's address. It comes from the environment (a repository
    secret in the deploy, which the runner masks in logs), so no address lives in this
    public repository."""
    value = os.environ.get(EMAIL_ENV, "").strip().lower()
    try:
        validate_email(value, check_deliverability=False)
    except EmailNotValidError:
        raise ValueError(f"{EMAIL_ENV} must name the provider operations account") from None
    return value


def valid_user(user: User | None) -> User:
    if (user is None or user.email != ops_email() or not user.email_verified
            or user.suspended or user.disabled or user.account_closed_at
            or hashlib.sha256(user.id.encode()).hexdigest() != USER_ID_SHA256):
        raise ValueError("Expected the active, verified, pinned provider operations account")
    return user


def checked_slug(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,127}", value):
        raise ValueError("Invalid provider dashboard identifier")
    return value


def catalog_slugs() -> set[str]:
    response = httpx.get(CATALOG, timeout=15, follow_redirects=False)
    response.raise_for_status()
    rows = response.json()["data"]
    if not isinstance(rows, list) or not 1 <= len(rows) <= 1000:
        raise ValueError("Unexpected provider catalog size")
    slugs = {checked_slug(row["id"]) for row in rows}
    if len(slugs) != len(rows):
        raise ValueError("Duplicate provider in catalog")
    return slugs


def sync(store: SpannerStore, providers: Iterable[str], *, apply: bool) -> int:
    target = {checked_slug(p) for p in providers}
    email = ops_email()
    user = valid_user(store.find_user_by_email(email))

    def roles() -> dict[str, str]:
        return {g.provider: g.role for g in store.list_provider_access_for_user(user.id)}

    before = roles()
    if any(before[p] != "viewer" for p in target.intersection(before)):
        raise ValueError("Existing non-viewer grant requires operator review")
    missing = sorted(target.difference(before))
    if not apply or not missing:
        return len(missing)

    def ensure_viewer(transaction: Any, provider: str) -> None:
        # Bind both identity rows and the destination grant to the same transaction.
        # A concurrent provisioner cannot overwrite a grant or upgrade its role here.
        read = store._read_entity_from
        owner = read(transaction, "email_user", email, dict, timeout=7)
        if not owner or owner.get("user_id") != user.id:
            raise ValueError("Provider operations account mapping changed")
        valid_user(read(transaction, "user", user.id, User, timeout=7))
        key = f"{user.id}#{provider}"
        current = read(transaction, "provider_access", key, ProviderAccessGrant, timeout=7)
        if current is None:
            store._write_entity_tx(transaction, "provider_access", key,
                                   ProviderAccessGrant(user.id, provider, role="viewer"))
        elif current.role != "viewer" or current.user_id != user.id or current.provider != provider:
            raise ValueError("Concurrent non-viewer or inconsistent grant; leaving it untouched")

    for provider in missing:
        store._run_in_transaction(lambda tx, p=provider: ensure_viewer(tx, p), attempts=2)
    after = roles()
    if not all(after.get(p) == "viewer" for p in target):
        raise RuntimeError("Provider viewer grant readback failed")
    return len(missing)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    catalog = catalog_slugs()
    project, instance, database = DATABASE
    store = SpannerStore(project_id=project, spanner_instance_id=instance,
                         spanner_database_id=database)
    count = sync(store, catalog, apply=args.apply)
    print(f"Public dashboards: {len(catalog)}; {'reconciled' if args.apply else 'missing'}: {count}")


if __name__ == "__main__":
    # The store's grpc channel can hang Python's own exit after the work is
    # done (trusted_router.job_exit), and the deploy step then hits its timeout.
    run_job(main)
