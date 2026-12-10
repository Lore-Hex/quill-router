"""Tell operators when a Pool offer stops taking work.

A provider's live offer can stop in three ways: the provider (or an operator)
pauses it, the exchange pauses it after repeated failed requests or suspends
it, or someone withdraws it. Each time an offer that was live stops being
live, ``report_offer_turned_off`` sends one Sentry error, after the change has
committed. Every turn-off gets its own Sentry issue, so each one notifies.

Kept free of heavy imports so the order book can call it.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from trusted_router.token_auction.lifecycle import OFFER_PAUSED_FOR_ERRORS, OfferStatus

if TYPE_CHECKING:
    from trusted_router.token_auction.book import Offer

log = logging.getLogger("trusted_router.token_auction.alerts")


def offer_off_cause(offer: Offer) -> str:
    """Return the words for why ``offer`` is not live."""
    if offer.status is OfferStatus.PAUSED:
        if offer.paused_for == OFFER_PAUSED_FOR_ERRORS:
            return "paused by Pool after repeated failed requests"
        return "paused"
    if offer.status is OfferStatus.SUSPENDED:
        return "suspended by the exchange"
    if offer.status is OfferStatus.WITHDRAWN:
        return "withdrawn"
    return offer.status.value


def report_offer_turned_off(before: Offer, after: Offer) -> bool:
    """Send one Sentry error when ``before`` was live and ``after`` is not.

    Call only after the change has committed. Returns True when an error was
    sent. Never raises: a missing or failing Sentry must not undo or fail the
    change, which has already happened.
    """
    if before.status is not OfferStatus.LIVE or after.status is OfferStatus.LIVE:
        return False
    cause = offer_off_cause(after)
    message = f"Pool offer turned off: {after.provider} {after.model} ({after.grade}) is {cause}"
    # INFO: the Sentry error below is the alert; this line is the record of it.
    log.info(
        "pool.offer_turned_off offer_id=%s provider=%s model=%s grade=%s status=%s paused_for=%s",
        after.offer_id,
        after.provider,
        after.model,
        after.grade,
        after.status.value,
        after.paused_for,
    )
    try:
        import sentry_sdk

        with sentry_sdk.new_scope() as scope:
            # One issue per turn-off, so each one notifies; the floodgate in
            # sentry_config still bounds a burst.
            scope.fingerprint = [
                "pool-offer-turned-off",
                after.offer_id,
                after.status.value,
                after.updated_at.isoformat(),
            ]
            scope.set_tag("pool_offer_id", after.offer_id)
            scope.set_tag("pool_provider", after.provider)
            scope.set_tag("pool_grade", after.grade)
            scope.set_tag("pool_offer_status", after.status.value)
            scope.set_tag("pool_paused_for", after.paused_for or "none")
            sentry_sdk.capture_message(message, level="error")
    except Exception:  # noqa: BLE001 - alerting must never fail a committed change
        log.exception("pool.offer_turned_off capture failed offer_id=%s", after.offer_id)
        return False
    return True
