"""Tell operators when a Pool offer stops taking work.

A provider's live offer can stop in three ways: the provider (or an operator)
pauses it, the exchange pauses it or suspends it, or someone withdraws it.
Each time an offer that was live stops being live, ``report_offer_turned_off``
sends one Sentry error, after the change has committed. Every one gets its own
Sentry issue, so each one notifies.

When Pool itself pauses an offer after an upstream error, the pause is a
15-minute cooldown (``overload.watch_for`` always builds a timed watch), and
the offer comes back on by itself when it ends, unless someone pauses,
suspends or withdraws it meanwhile. Its error says so; every other stop says
the offer was turned off.

These errors have their own budget in ``sentry_config`` (named by the
fingerprint's first element, ``OFFER_TURNED_OFF_FINGERPRINT``), so a burst of
unrelated errors cannot silence them. An error Sentry does not accept is
logged at WARNING; the change itself is always in ``auction_events``.

Kept free of heavy imports so the order book can call it.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from trusted_router.token_auction.lifecycle import OFFER_PAUSED_FOR_ERRORS, OfferStatus

if TYPE_CHECKING:
    from trusted_router.token_auction.book import Offer

log = logging.getLogger("trusted_router.token_auction.alerts")

OFFER_TURNED_OFF_FINGERPRINT = "pool-offer-turned-off"

# The length of Pool's automatic pause: ``cooldown_until`` is set to the pause
# time plus ``interval '15 minutes'`` in ``overload.OverloadWatch.report``.
OFFER_COOLDOWN_MINUTES = 15


def offer_off_cause(offer: Offer) -> str:
    """Return the words for why ``offer`` is not live."""
    if offer.status is OfferStatus.PAUSED:
        if offer.paused_for == OFFER_PAUSED_FOR_ERRORS:
            return (
                f"paused by Pool for a {OFFER_COOLDOWN_MINUTES}-minute cooldown "
                "after an upstream error"
            )
        return "paused"
    if offer.status is OfferStatus.SUSPENDED:
        return "suspended by the exchange"
    if offer.status is OfferStatus.WITHDRAWN:
        return "withdrawn"
    return offer.status.value


def offer_stopped_message(offer: Offer) -> str:
    """Return the Sentry message for ``offer``, which has just stopped being live."""
    name = f"{offer.provider} {offer.model} ({offer.grade})"
    if offer.status is OfferStatus.PAUSED and offer.paused_for == OFFER_PAUSED_FOR_ERRORS:
        return (
            f"Pool {OFFER_COOLDOWN_MINUTES}-minute cooldown: {name} is paused after an "
            "upstream error and comes back on by itself"
        )
    return f"Pool offer turned off: {name} is {offer_off_cause(offer)}"


def report_offer_turned_off(before: Offer, after: Offer) -> bool:
    """Send one Sentry error when ``before`` was live and ``after`` is not.

    Call only after the change has committed. Returns True only when the
    Sentry SDK took the error for sending (an event id); delivery after that
    is the SDK's. Never raises: a missing or failing Sentry, or a failing log
    handler, must not fail the change, which has already happened.
    """
    if before.status is not OfferStatus.LIVE or after.status is OfferStatus.LIVE:
        return False
    try:
        return _send(after)
    except Exception:  # noqa: BLE001 - alerting must never fail a committed change
        try:
            log.exception("pool.offer_turned_off capture failed offer_id=%s", after.offer_id)
        except Exception:  # noqa: BLE001,S110 - nothing left to tell
            pass
        return False


def _send(after: Offer) -> bool:
    import sentry_sdk

    message = offer_stopped_message(after)
    with sentry_sdk.new_scope() as scope:
        # One issue per turn-off, so each one notifies; the operator-alert
        # budget in sentry_config still bounds a burst.
        scope.fingerprint = [
            OFFER_TURNED_OFF_FINGERPRINT,
            after.offer_id,
            after.status.value,
            after.updated_at.isoformat(),
        ]
        scope.set_tag("pool_offer_id", after.offer_id)
        scope.set_tag("pool_provider", after.provider)
        scope.set_tag("pool_grade", after.grade)
        scope.set_tag("pool_offer_status", after.status.value)
        scope.set_tag("pool_paused_for", after.paused_for or "none")
        event_id = sentry_sdk.capture_message(message, level="error")
    fields = (
        after.offer_id,
        after.provider,
        after.model,
        after.grade,
        after.status.value,
        after.paused_for,
    )
    if event_id is None:
        # WARNING when Sentry can send but did not take the error (its budget
        # or another filter); INFO when this process has nowhere to send it
        # (no client or no DSN: tests, local runs).
        can_send = getattr(sentry_sdk.get_client(), "transport", None) is not None
        log.log(
            logging.WARNING if can_send else logging.INFO,
            "pool.offer_turned_off not sent to Sentry offer_id=%s provider=%s model=%s "
            "grade=%s status=%s paused_for=%s",
            *fields,
        )
        return False
    # INFO: the Sentry error is the alert; this line records its handoff.
    log.info(
        "pool.offer_turned_off offer_id=%s provider=%s model=%s grade=%s status=%s "
        "paused_for=%s sentry_event=%s",
        *fields,
        event_id,
    )
    return True
