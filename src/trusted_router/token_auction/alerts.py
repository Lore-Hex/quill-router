"""Tell operators when a Pool offer stops taking work.

A provider's live offer can stop in three ways: the provider (or an operator)
pauses it, the exchange pauses it or suspends it, or someone withdraws it.
Each time an offer that was live stops being live, ``report_offer_turned_off``
sends one Sentry error, after the change has committed. Every one gets its own
Sentry issue, so each one notifies.

When Pool itself pauses an offer after an upstream error, the pause is
normally a 15-minute cooldown (``overload.watch_for`` builds a timed watch),
and the offer comes back on by itself when it ends, unless someone pauses,
suspends or withdraws it meanwhile. The book tells this function whether the
pause it committed is such a dated cooldown (``timed_cooldown``); only then
does the error say so. An undated error pause (the cooldown column missing
during an upgrade) and every other stop say the offer was turned off.

When Pool pauses an offer for errors, the error names what the gateways
reported (``PauseCause``): the HTTP statuses, the newest one, and whether a
report said the provider's own upstream account rejected the request (the
gateway sends that when the account is out of credit).

These errors have their own budget in ``sentry_config`` (named by the
fingerprint's first element, ``OFFER_TURNED_OFF_FINGERPRINT``), so a burst of
unrelated errors cannot silence them. An error Sentry does not accept is
logged at WARNING; the change itself is always in ``auction_events``.

Kept free of heavy imports so the order book can call it.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

from trusted_router.token_auction.lifecycle import OFFER_PAUSED_FOR_ERRORS, OfferStatus

if TYPE_CHECKING:
    from trusted_router.token_auction.book import Offer

log = logging.getLogger("trusted_router.token_auction.alerts")

OFFER_TURNED_OFF_FINGERPRINT = "pool-offer-turned-off"

# The length of Pool's automatic pause: ``cooldown_until`` is set to the pause
# time plus ``interval '15 minutes'`` in ``overload.OverloadWatch.report``.
OFFER_COOLDOWN_MINUTES = 15

_PLAIN_LOG_FIELD = re.compile(r"[A-Za-z0-9._:/@+-]+")


def log_field(value: object) -> str:
    """One field of a ``key=value`` log line, kept to one token.

    Offer ids, providers, models and grades are caller-chosen text that may hold
    spaces, ``=``, quotes or newlines (the book only bounds their length), so
    anything but a plain token is written as a JSON string.
    """
    text = str(value)
    if _PLAIN_LOG_FIELD.fullmatch(text):
        return text
    return json.dumps(text, ensure_ascii=True)


@dataclass(frozen=True)
class PauseCause:
    """What the gateways reported for an error pause (``auction_overload_pauses``).

    ``status_codes`` are the distinct HTTP statuses counted in the window,
    ``last_status_code`` the newest, and ``account_reports`` how many reports
    said the provider's own upstream account rejected the request
    (``provider_account:`` details; today the gateway sends only out of credit).
    """

    status_codes: tuple[int, ...]
    last_status_code: int
    account_reports: int

    @property
    def codes(self) -> tuple[int, ...]:
        """The statuses to name: the newest one when the row lists none."""
        return self.status_codes or (self.last_status_code,)

    def words(self) -> str:
        """Return the cause as a parenthesis, for example ``(HTTP 429, 502)``."""
        text = "HTTP " + ", ".join(str(code) for code in self.codes)
        if self.account_reports:
            text += "; provider account rejected"
        return f"({text})"


def offer_off_cause(offer: Offer) -> str:
    """Return the words for why ``offer`` is not live."""
    if offer.status is OfferStatus.PAUSED:
        if offer.paused_for == OFFER_PAUSED_FOR_ERRORS:
            return "paused by Pool after an upstream error"
        return "paused"
    if offer.status is OfferStatus.SUSPENDED:
        return "suspended by the exchange"
    if offer.status is OfferStatus.WITHDRAWN:
        return "withdrawn"
    return offer.status.value


def offer_stopped_message(
    offer: Offer, *, timed_cooldown: bool = False, cause: PauseCause | None = None
) -> str:
    """Return the Sentry message for ``offer``, which has just stopped being live.

    ``timed_cooldown`` is true only when Pool's error pause of ``offer`` has a
    cooldown deadline, after which the round turns it back on. ``cause``, for
    an error pause, is what the gateways reported; it is named after the error.
    """
    name = f"{offer.provider} {offer.model} ({offer.grade})"
    error_pause = offer.status is OfferStatus.PAUSED and offer.paused_for == OFFER_PAUSED_FOR_ERRORS
    why = f" {cause.words()}" if error_pause and cause is not None else ""
    if timed_cooldown and error_pause:
        return (
            f"Pool {OFFER_COOLDOWN_MINUTES}-minute cooldown: {name} is paused after an "
            f"upstream error{why} and comes back on by itself"
        )
    return f"Pool offer turned off: {name} is {offer_off_cause(offer)}{why}"


def report_offer_turned_off(
    before: Offer,
    after: Offer,
    *,
    timed_cooldown: bool = False,
    cause: PauseCause | None = None,
) -> bool:
    """Send one Sentry error when ``before`` was live and ``after`` is not.

    ``timed_cooldown`` says the pause that made ``after`` is Pool's dated
    cooldown, and ``cause`` what the gateways reported for an error pause
    (``offer_stopped_message``).

    Call only after the change has committed. Returns True only when the
    Sentry SDK took the error for sending (an event id); delivery after that
    is the SDK's. Never raises: a missing or failing Sentry, or a failing log
    handler, must not fail the change, which has already happened.
    """
    if before.status is not OfferStatus.LIVE or after.status is OfferStatus.LIVE:
        return False
    try:
        return _send(after, timed_cooldown=timed_cooldown, cause=cause)
    except Exception:  # noqa: BLE001 - alerting must never fail a committed change
        try:
            log.exception(
                "pool.offer_turned_off capture failed offer_id=%s", log_field(after.offer_id)
            )
        except Exception:  # noqa: BLE001,S110 - nothing left to tell
            pass
        return False


def _send(after: Offer, *, timed_cooldown: bool, cause: PauseCause | None) -> bool:
    import sentry_sdk

    if after.status is not OfferStatus.PAUSED or after.paused_for != OFFER_PAUSED_FOR_ERRORS:
        cause = None
    message = offer_stopped_message(after, timed_cooldown=timed_cooldown, cause=cause)
    statuses = ",".join(str(code) for code in cause.codes) if cause else ""
    last_status = str(cause.last_status_code) if cause else ""
    account_rejected = "yes" if cause and cause.account_reports else "no"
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
        if cause is not None:
            scope.set_tag("pool_http_statuses", statuses)
            scope.set_tag("pool_last_http_status", last_status)
            scope.set_tag("pool_provider_account_rejected", account_rejected)
        event_id = sentry_sdk.capture_message(message, level="error")
    fields = (
        log_field(after.offer_id),
        log_field(after.provider),
        log_field(after.model),
        log_field(after.grade),
        after.status.value,
        log_field(after.paused_for),
        statuses or "-",
        last_status or "-",
        account_rejected if cause else "-",
    )
    if event_id is None:
        # WARNING when Sentry can send but did not take the error (its budget
        # or another filter); INFO when this process has nowhere to send it
        # (no client or no DSN: tests, local runs).
        can_send = getattr(sentry_sdk.get_client(), "transport", None) is not None
        log.log(
            logging.WARNING if can_send else logging.INFO,
            "pool.offer_turned_off not sent to Sentry offer_id=%s provider=%s model=%s "
            "grade=%s status=%s paused_for=%s http_statuses=%s last_http_status=%s "
            "account_rejected=%s",
            *fields,
        )
        return False
    # INFO: the Sentry error is the alert; this line records its handoff.
    log.info(
        "pool.offer_turned_off offer_id=%s provider=%s model=%s grade=%s status=%s "
        "paused_for=%s http_statuses=%s last_http_status=%s account_rejected=%s "
        "sentry_event=%s",
        *fields,
        event_id,
    )
    return True
