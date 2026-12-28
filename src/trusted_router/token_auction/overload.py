"""Pausing new Pool work and notifying the affected provider.

The first qualifying upstream error starts a 15-minute provider-wide pause.
Existing undated error holds keep the previous manual-resume behavior.

Turning the offer back on appends an ``offer_resumed`` event to
``auction_events``, which advances the live-period marker and restarts the
failure count from zero.
"""

from __future__ import annotations

import html
import logging
import math
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Protocol

from trusted_router.safe_logging import safe_log
from trusted_router.services.email import (
    EmailMessage,
    alert_sender_configured,
    get_email_service,
)
from trusted_router.token_auction import cooldown
from trusted_router.token_auction.alerts import PauseCause, log_field
from trusted_router.token_auction.book import NotFoundError, RuleError
from trusted_router.token_auction.lifecycle import (
    OFFER_PAUSED_FOR_ERRORS,
    OfferStatus,
    is_whole,
)

if TYPE_CHECKING:
    import psycopg
    from psycopg_pool import ConnectionPool

    from trusted_router.config import Settings
    from trusted_router.storage_models import ProviderAccessGrant, User
    from trusted_router.token_auction.book import AuctionBook, Offer
    from trusted_router.token_auction.service import AuctionService

logger = logging.getLogger(__name__)

# Default HTTP failure statuses that count toward pausing an offer.
DEFAULT_COUNTED_STATUSES: frozenset[int] = frozenset({401, 402, 403, 404, 408, 429}) | frozenset(
    range(500, 600)
)

# Fixed detail prefix marking a failure of the provider's own upstream account.
PROVIDER_ACCOUNT_PREFIX = "provider_account:"

_MAX_DETAIL_CHARS = 200
ANNOUNCE_CLAIM_SECONDS = 300
ANNOUNCE_SEND_SECONDS = 240


@dataclass(frozen=True)
class OverloadPause:
    """One pause of an offer after repeated failures of its provider."""

    pause_id: int
    offer_id: str
    report_count: int
    window_seconds: int
    status_codes: tuple[int, ...]
    last_status_code: int
    created_at: datetime
    account_reports: int = 0
    cooldown_until: datetime | None = None


@dataclass(frozen=True)
class OverloadOutcome:
    """What one report led to: ``offer_paused`` is the offer's state now."""

    offer_id: str
    offer_paused: bool


@dataclass(frozen=True)
class AnnounceOutcome:
    """Result of one attempt to email a pause's portal recipients."""

    recipients: int
    sent: int
    outstanding: int


class AnnounceProgress:
    """Per-recipient delivery progress and send deadline for one announce attempt."""

    def __init__(
        self,
        *,
        pool: ConnectionPool[Any],
        pause_id: int,
        already_sent: frozenset[str],
        started_at: float | None = None,
        deadline: float | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._pool = pool
        self._pause_id = pause_id
        self._already_sent = already_sent
        self._clock = clock
        self._deadline = deadline
        self._started_at = self._monotonic() if started_at is None else started_at

    def _monotonic(self) -> float:
        return time.monotonic() if self._clock is None else self._clock()

    def already_sent(self) -> frozenset[str]:
        return self._already_sent

    def record_sent(self, user_id: str) -> None:
        with self._pool.connection() as conn, conn.transaction():
            conn.execute(
                """
                INSERT INTO auction_overload_pause_emails (pause_id, user_id)
                VALUES (%s, %s)
                ON CONFLICT (pause_id, user_id) DO NOTHING
                """,
                [self._pause_id, user_id],
            )

    def out_of_time(self) -> bool:
        now = self._monotonic()
        if now - self._started_at >= ANNOUNCE_SEND_SECONDS:
            return True
        return self._deadline is not None and now >= self._deadline

    def still_owed(self) -> bool:
        with self._pool.connection() as conn, conn.transaction():
            row = conn.execute(
                """
                SELECT 1
                FROM auction_overload_pauses p
                JOIN auction_offers o ON o.offer_id = p.offer_id
                WHERE p.pause_id = %s
                  AND p.emailed_at IS NULL
                  AND (to_jsonb(p)->>'cooldown_until' IS NOT NULL OR (o.status = 'paused' AND o.paused_for = %s
                  AND p.resume_event_id = (
                      SELECT COALESCE(max(e.event_id), 0)
                      FROM auction_events e
                      WHERE e.kind = 'offer_resumed' AND e.offer_id = p.offer_id
                  )))
                """,
                [self._pause_id, OFFER_PAUSED_FOR_ERRORS],
            ).fetchone()
            return row is not None


Announce = Callable[[OverloadPause, "Offer", AnnounceProgress], AnnounceOutcome]


class OverloadRecipientStore(Protocol):
    """Minimal store surface needed to resolve portal recipients for a provider."""

    def list_provider_access_for_provider(self, provider: str) -> list[ProviderAccessGrant]: ...

    def get_user(self, user_id: str) -> User | None: ...


def _parse_status_codes(raw: str) -> tuple[int, ...]:
    return tuple(int(part.strip()) for part in raw.split(",") if part.strip())


def _pause_from_row(row: tuple[Any, ...]) -> OverloadPause:
    created_at: datetime = row[6]
    return OverloadPause(
        pause_id=int(row[0]),
        offer_id=str(row[1]),
        report_count=int(row[2]),
        window_seconds=int(row[3]),
        status_codes=_parse_status_codes(str(row[4])),
        last_status_code=int(row[5]),
        created_at=created_at.astimezone(UTC),
        account_reports=int(row[7]),
        cooldown_until=row[8] if len(row) > 8 else None,
    )


class OverloadWatch:
    """Counts a provider's failures for each offer and pauses the offer."""

    def __init__(
        self,
        *,
        book: AuctionBook,
        pool: ConnectionPool[Any],
        threshold: int,
        window_seconds: int,
        counted_statuses: frozenset[int],
        timed: bool = False,
        clock: Callable[[], float] | None = None,
    ) -> None:
        if not is_whole(threshold) or threshold < 1:
            raise ValueError("threshold must be a whole number of at least 1")
        if not is_whole(window_seconds) or window_seconds < 1:
            raise ValueError("window_seconds must be a whole number of at least 1")
        if not isinstance(counted_statuses, frozenset) or not counted_statuses:
            raise ValueError("counted_statuses must be a non-empty frozenset of HTTP status codes")
        for code in counted_statuses:
            if not is_whole(code) or not 100 <= code <= 599:
                raise ValueError(f"counted_statuses contains invalid HTTP status code: {code!r}")
        self._book = book
        self._pool = pool
        self._threshold = threshold
        self._window_seconds = window_seconds
        self._counted_statuses = counted_statuses
        self._timed = timed
        self._clock = clock

    def _monotonic(self) -> float:
        return time.monotonic() if self._clock is None else self._clock()

    def _count_window_reports(
        self,
        conn: psycopg.Connection[Any],
        offer_id: str,
        resume_event_id: int,
    ) -> tuple[int, tuple[int, ...], int | None, int]:
        count_row = conn.execute(
            """
            SELECT COUNT(*),
                   ARRAY_AGG(DISTINCT status_code ORDER BY status_code),
                   (ARRAY_AGG(status_code ORDER BY reported_at DESC, report_id DESC))[1],
                   COUNT(*) FILTER (WHERE provider_account)
            FROM auction_overload_reports
            WHERE offer_id = %s
              AND resume_event_id = %s
              AND counted
              AND reported_at >= clock_timestamp() - (%s * interval '1 second')
            """,
            [offer_id, resume_event_id, self._window_seconds],
        ).fetchone()
        assert count_row is not None
        report_count = int(count_row[0])
        distinct_codes = tuple(int(code) for code in (count_row[1] or ()))
        newest_status = int(count_row[2]) if count_row[2] is not None else None
        account_reports = int(count_row[3])
        return report_count, distinct_codes, newest_status, account_reports

    def report(
        self,
        *,
        grant_id: str,
        gateway_id: str,
        status_code: int,
        detail: str = "",
        announce: Announce | None = None,
    ) -> OverloadOutcome:
        if not is_whole(status_code) or not 100 <= status_code <= 599:
            raise ValueError("status_code must be an integer between 100 and 599")

        grant = self._book.get_grant(grant_id)
        if grant is None or grant.claimed_by != gateway_id:
            raise NotFoundError(f"grant {grant_id!r} does not exist")

        offer_id = grant.offer_id
        provider_account = detail.startswith(PROVIDER_ACCOUNT_PREFIX)
        counts_when_live = status_code in self._counted_statuses or provider_account
        clean_detail = detail.replace("\x00", "").encode("utf-8", "replace").decode("utf-8")[
            :_MAX_DETAIL_CHARS
        ]
        should_pause = False

        with self._pool.connection() as conn, conn.transaction():
            timed = self._timed and cooldown.ready(conn)
            conn.execute(
                "SELECT pg_advisory_xact_lock("
                "hashtextextended('auction_overload:' || 'auction_offers'::regclass::oid::text || ':' || %s, 0)"
                ")",
                [offer_id],
            )
            grant_row = conn.execute(
                "SELECT 1 FROM auction_grants WHERE grant_id = %s FOR KEY SHARE",
                [grant_id],
            ).fetchone()
            if grant_row is None:
                raise NotFoundError(f"grant {grant_id!r} does not exist")
            offer_lock_row = conn.execute(
                "SELECT 1 FROM auction_offers WHERE offer_id = %s FOR KEY SHARE",
                [offer_id],
            ).fetchone()
            if offer_lock_row is None:
                raise NotFoundError(f"offer {offer_id!r} does not exist")

            offer_row = conn.execute(
                """
                SELECT status,
                       (
                           SELECT COALESCE(max(event_id), 0)
                           FROM auction_events
                           WHERE kind = 'offer_resumed' AND offer_id = %s
                       ),
                       provider
                FROM auction_offers
                WHERE offer_id = %s
                """,
                [offer_id, offer_id],
            ).fetchone()
            if offer_row is None:
                raise NotFoundError(f"offer {offer_id!r} does not exist")
            offer_status = OfferStatus(offer_row[0])
            resume_event_id = int(offer_row[1])
            offer_provider = str(offer_row[2])
            counted = counts_when_live and offer_status is OfferStatus.LIVE

            conn.execute(
                """
                INSERT INTO auction_overload_reports (
                    offer_id, grant_id, gateway_id, status_code, counted, provider_account,
                    detail, resume_event_id, reported_at
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, clock_timestamp())
                """,
                [
                    offer_id,
                    grant_id,
                    gateway_id,
                    status_code,
                    counted,
                    provider_account,
                    clean_detail,
                    resume_event_id,
                ],
            )

            if counted:
                report_count, _, _, _ = self._count_window_reports(conn, offer_id, resume_event_id)
                if report_count >= (1 if timed else self._threshold):
                    should_pause = True

        def log_report() -> None:
            # One line per stored report, so why an offer paused (or did not) is
            # in the logs and not only in the exchange database; the pause itself
            # is logged as pool.offer_turned_off. Written after the pause was
            # tried, whatever came of it, so no log handler can hold it up. The
            # gateway's detail is free text: only whether it named the provider's
            # account is logged, and the gateway is not named.
            safe_log(
                logger,
                logging.INFO,
                "auction_overload.report offer_id=%s provider=%s grant_id=%s "
                "status_code=%d counted=%s provider_account=%s offer_status=%s "
                "threshold_reached=%s",
                log_field(offer_id),
                log_field(offer_provider),
                log_field(grant_id),
                status_code,
                counted,
                provider_account,
                offer_status.value,
                should_pause,
            )

        if should_pause:
            cause: PauseCause | None = None

            def guard(conn: psycopg.Connection[Any], locked_offer: Offer) -> bool:
                nonlocal cause
                if locked_offer.status is not OfferStatus.LIVE:
                    return False
                marker_row = conn.execute(
                    """
                    SELECT COALESCE(max(event_id), 0)
                    FROM auction_events
                    WHERE kind = 'offer_resumed' AND offer_id = %s
                    """,
                    [offer_id],
                ).fetchone()
                assert marker_row is not None
                current_resume_event_id = int(marker_row[0])
                if timed:
                    if current_resume_event_id != resume_event_id:
                        return False
                    # Serialize starts across the provider's offers/grades;
                    # reports already in flight do not advance the deadline.
                    conn.execute(
                        "SELECT pg_advisory_xact_lock(hashtextextended('pool_provider_cooldown:' || "
                        "'auction_offers'::regclass::oid::text || ':' || %s, 0))", [locked_offer.provider],
                    )
                    if locked_offer.provider in cooldown.held_providers(conn):
                        return False
                current_count, distinct_codes, newest_status, account_reports = (
                    self._count_window_reports(conn, offer_id, current_resume_event_id)
                )
                if current_count < (1 if timed else self._threshold):
                    return False
                status_codes_text = ", ".join(str(code) for code in distinct_codes)
                last_status = newest_status if newest_status is not None else status_code
                cause = PauseCause(
                    status_codes=distinct_codes,
                    last_status_code=last_status,
                    account_reports=account_reports,
                )
                inserted = conn.execute(
                    """
                    INSERT INTO auction_overload_pauses (
                        offer_id,
                        resume_event_id,
                        report_count,
                        account_reports,
                        window_seconds,
                        status_codes,
                        last_status_code,
                        created_at
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, now())
                    ON CONFLICT (offer_id, resume_event_id) DO NOTHING
                    """,
                    [
                        offer_id,
                        current_resume_event_id,
                        current_count,
                        account_reports,
                        self._window_seconds,
                        status_codes_text,
                        last_status,
                    ],
                )
                if timed and inserted.rowcount:
                    conn.execute(
                        """UPDATE auction_overload_pauses SET cooldown_until = clock_timestamp() + interval '15 minutes'
                           WHERE offer_id = %s AND resume_event_id = %s""", [offer_id, current_resume_event_id],
                    )
                return inserted.rowcount == 1

            try:
                self._book.pause_offer(
                    offer_id,
                    paused_for=OFFER_PAUSED_FOR_ERRORS,
                    only_if=guard,
                    cause=lambda: cause,
                )
            except RuleError:
                pass
            finally:
                log_report()
        else:
            log_report()

        offer = self._book.get_offer(offer_id)
        offer_paused = (
            offer is not None
            and offer.status is OfferStatus.PAUSED
            and offer.paused_for == OFFER_PAUSED_FOR_ERRORS
        )

        if offer_paused and announce is not None:
            self.announce_offer(offer_id, announce)
            offer = self._book.get_offer(offer_id)
            offer_paused = (
                offer is not None
                and offer.status is OfferStatus.PAUSED
                and offer.paused_for == OFFER_PAUSED_FOR_ERRORS
            )

        if timed and offer and not offer_paused:
            with self._pool.connection() as conn:
                offer_paused = offer.provider in cooldown.held_providers(conn)
        return OverloadOutcome(offer_id=offer_id, offer_paused=offer_paused)

    def pending_announcements(self) -> int:
        with self._pool.connection() as conn, conn.transaction():
            row = conn.execute(
                """
                SELECT COUNT(*)
                FROM auction_overload_pauses p
                JOIN auction_offers o ON o.offer_id = p.offer_id
                WHERE p.emailed_at IS NULL
                  AND p.created_at > now() - interval '1 day'
                  AND (to_jsonb(p)->>'cooldown_until' IS NOT NULL OR (o.status = 'paused' AND o.paused_for = %s
                  AND p.resume_event_id = (
                      SELECT COALESCE(max(e.event_id), 0) FROM auction_events e
                      WHERE e.kind = 'offer_resumed' AND e.offer_id = p.offer_id
                  )))
                """,
                [OFFER_PAUSED_FOR_ERRORS],
            ).fetchone()
            assert row is not None
            return int(row[0])

    def announce_unsent(
        self,
        announce: Announce,
        *,
        limit: int = 20,
        budget_seconds: float | None = None,
    ) -> int:
        if not is_whole(limit) or not 1 <= limit <= 100:
            raise ValueError("limit must be a whole number between 1 and 100")
        if budget_seconds is not None and (
            isinstance(budget_seconds, bool)
            or not isinstance(budget_seconds, (int, float))
            or budget_seconds < 0
            or math.isnan(budget_seconds)
        ):
            raise ValueError("budget_seconds must be a non-negative number")

        started_at = self._monotonic()
        deadline = None if budget_seconds is None else started_at + budget_seconds

        due = 0
        announced = 0
        attempted = 0
        finished = 0
        budget_ended = False
        try:
            with self._pool.connection() as conn, conn.transaction():
                rows = conn.execute(
                    """
                    SELECT p.offer_id, count(*) OVER (),
                           CASE WHEN to_jsonb(p)->>'cooldown_until' IS NOT NULL THEN p.pause_id END
                    FROM auction_overload_pauses p
                    JOIN auction_offers o ON o.offer_id = p.offer_id
                    WHERE p.emailed_at IS NULL
                      AND p.created_at > now() - interval '1 day'
                      AND (
                          p.announce_claimed_at IS NULL
                          OR p.announce_claimed_at < now() - (%s * interval '1 second')
                      )
                      AND (to_jsonb(p)->>'cooldown_until' IS NOT NULL OR (o.status = 'paused' AND o.paused_for = %s
                      AND p.resume_event_id = (
                          SELECT COALESCE(max(e.event_id), 0) FROM auction_events e
                          WHERE e.kind = 'offer_resumed' AND e.offer_id = p.offer_id
                      )))
                    ORDER BY p.announce_attempted_at NULLS FIRST, p.pause_id
                    LIMIT %s
                    """,
                    [ANNOUNCE_CLAIM_SECONDS, OFFER_PAUSED_FOR_ERRORS, limit],
                ).fetchall()
                due = int(rows[0][1]) if rows else 0

            for row in rows:
                if deadline is not None and self._monotonic() >= deadline:
                    budget_ended = True
                    break
                attempted += 1
                delivered = (
                    self._announce_offer(str(row[0]), announce, deadline=deadline, pause_id=row[2])
                    if row[2] is not None else self.announce_offer(str(row[0]), announce, deadline=deadline)
                )
                finished += 1
                if delivered:
                    announced += 1
        except Exception as exc:
            if due > 0:
                logger.error(
                    "auction_overload.announce_interrupted pauses=%d error_type=%s",
                    due - finished,
                    type(exc).__name__,
                )
            raise
        not_attempted = due - attempted
        if not_attempted > 0:
            logger.error(
                "auction_overload.announce_not_attempted pauses=%d reason=%s",
                not_attempted,
                "budget_ended" if budget_ended else "over_limit",
            )
        return announced

    def announce_offer(
        self,
        offer_id: str,
        announce: Announce,
        *,
        deadline: float | None = None,
    ) -> bool:
        return self._announce_offer(offer_id, announce, deadline=deadline)

    def _announce_offer(
        self,
        offer_id: str,
        announce: Announce,
        *,
        deadline: float | None = None,
        pause_id: int | None = None,
    ) -> bool:
        offer = self._book.get_offer(offer_id)
        if offer is None or (
            pause_id is None and (offer.status is not OfferStatus.PAUSED or offer.paused_for != OFFER_PAUSED_FOR_ERRORS)
        ):
            return False
        started_at = self._monotonic()
        claimed = self._claim_announcement(offer_id, pause_id)
        if claimed is None:
            return False
        pause, claim_token = claimed
        try:
            already_sent = self._already_sent_users(pause.pause_id)
            progress = AnnounceProgress(
                pool=self._pool,
                pause_id=pause.pause_id,
                already_sent=already_sent,
                started_at=started_at,
                deadline=deadline,
                clock=self._clock,
            )
            outcome = announce(pause, offer, progress)
        except Exception as exc:
            logger.error(
                "auction_overload.announce_failed offer_id=%s pause_id=%d error_type=%s",
                offer_id,
                pause.pause_id,
                type(exc).__name__,
            )
            self._release_announcement(offer_id, pause.pause_id, claim_token)
            return False
        if outcome.outstanding == 0:
            return self._finish_announcement(offer_id, pause.pause_id, claim_token)
        self._release_announcement(offer_id, pause.pause_id, claim_token)
        return False

    def _claim_announcement(self, offer_id: str, pause_id: int | None = None) -> tuple[OverloadPause, str] | None:
        token = uuid.uuid4().hex
        with self._pool.connection() as conn, conn.transaction():
            row = conn.execute(
                """
                UPDATE auction_overload_pauses
                SET announce_claimed_at = now(),
                    announce_claim_token = %s,
                    announce_attempted_at = clock_timestamp()
                WHERE offer_id = %s
                  AND ((%s::bigint IS NULL AND resume_event_id = (
                      SELECT COALESCE(max(event_id), 0)
                      FROM auction_events
                      WHERE kind = 'offer_resumed' AND offer_id = %s
                  )) OR (pause_id = %s AND to_jsonb(auction_overload_pauses)->>'cooldown_until' IS NOT NULL))
                  AND emailed_at IS NULL
                  AND created_at > now() - interval '1 day'
                  AND (
                      announce_claimed_at IS NULL
                      OR announce_claimed_at < now() - (%s * interval '1 second')
                  )
                RETURNING pause_id, offer_id, report_count, window_seconds,
                          status_codes, last_status_code, created_at, account_reports,
                          (to_jsonb(auction_overload_pauses)->>'cooldown_until')::timestamptz
                """,
                [token, offer_id, pause_id, offer_id, pause_id, ANNOUNCE_CLAIM_SECONDS],
            ).fetchone()
            return (_pause_from_row(row), token) if row is not None else None

    def _already_sent_users(self, pause_id: int) -> frozenset[str]:
        with self._pool.connection() as conn, conn.transaction():
            rows = conn.execute(
                """
                SELECT user_id
                FROM auction_overload_pause_emails
                WHERE pause_id = %s
                """,
                [pause_id],
            ).fetchall()
            return frozenset(str(row[0]) for row in rows)

    def _finish_announcement(self, offer_id: str, pause_id: int, claim_token: str) -> bool:
        with self._pool.connection() as conn, conn.transaction():
            cur = conn.execute(
                """
                UPDATE auction_overload_pauses
                SET emailed_at = now(),
                    recipients = (
                        SELECT COUNT(*)
                        FROM auction_overload_pause_emails
                        WHERE pause_id = %s
                    ),
                    announce_claimed_at = NULL,
                    announce_claim_token = NULL
                WHERE pause_id = %s
                  AND emailed_at IS NULL
                  AND announce_claim_token = %s
                """,
                [pause_id, pause_id, claim_token],
            )
            if cur.rowcount == 0:
                logger.warning(
                    "auction_overload.announce_claim_lost offer_id=%s pause_id=%d",
                    offer_id,
                    pause_id,
                )
                return False
            return True

    def _release_announcement(self, offer_id: str, pause_id: int, claim_token: str) -> None:
        with self._pool.connection() as conn, conn.transaction():
            cur = conn.execute(
                """
                UPDATE auction_overload_pauses
                SET announce_claimed_at = NULL,
                    announce_claim_token = NULL
                WHERE pause_id = %s
                  AND emailed_at IS NULL
                  AND announce_claim_token = %s
                """,
                [pause_id, claim_token],
            )
            if cur.rowcount == 0:
                logger.warning(
                    "auction_overload.announce_claim_lost offer_id=%s pause_id=%d",
                    offer_id,
                    pause_id,
                )


def _format_window(window_seconds: int) -> str:
    if window_seconds % 60 == 0:
        minutes = window_seconds // 60
        return "1 minute" if minutes == 1 else f"{minutes} minutes"
    return "1 second" if window_seconds == 1 else f"{window_seconds} seconds"


def build_overload_pause_email(
    *,
    to: str,
    offer: Offer,
    pause: OverloadPause,
    portal_url: str,
) -> EmailMessage:
    """Build the provider alert email sent when Pool switches an offer off."""
    window_text = _format_window(pause.window_seconds)
    status_list = ", ".join(str(code) for code in pause.status_codes)
    if pause.cooldown_until is not None:
        until = pause.cooldown_until.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S UTC")
        paragraphs = [
            f"Pool paused new work for {offer.provider} for 15 minutes, until {until}.",
            f"Observed on {offer.model} ({offer.grade}): HTTP {pause.last_status_code}.",
        ]
        if pause.account_reports:
            paragraphs.append("The gateway reported a provider-side account rejection. Check endpoint access and credentials.")
        paragraphs.append(
            "Otherwise eligible offers can receive Pool work again after the cooldown. "
            "Manual pauses and suspensions remain in effect. Ordinary routing is unchanged."
        )
        return EmailMessage(
            to=to, subject=f"Pool: 15-minute cooldown for {offer.provider}",
            text_body="\n\n".join([*paragraphs, portal_url]),
            html_body="".join(f"<p>{html.escape(p)}</p>" for p in paragraphs)
            + f'<p><a href="{html.escape(portal_url, quote=True)}">Provider portal</a></p>',
            mail_class="pool_offer_paused", sender_profile="alerts",
        )
    failed_phrase = (
        "1 request failed"
        if pause.report_count == 1
        else f"{pause.report_count} requests failed"
    )
    account_sentence = ""
    if pause.account_reports > 0:
        if pause.account_reports >= pause.report_count:
            account_sentence = (
                " In each of them your account at the provider refused the request "
                "(an upstream account rejection)."
            )
        else:
            account_sentence = (
                f" In {pause.account_reports} of them your account at the provider refused "
                "the request (an upstream account rejection)."
            )
    subject = f"Pool turned off your offer for {offer.model}: requests to it failed"
    text_body = (
        f"Pool turned off your offer {offer.offer_id} for {offer.model} "
        f"(grade: {offer.grade}) because requests to it failed.\n\n"
        f"What we saw: {failed_phrase} in the last {window_text}. "
        f"The most recent failure returned HTTP {pause.last_status_code}. "
        f"HTTP statuses seen: {status_list}.{account_sentence}\n\n"
        "Pool has stopped sending work to this offer. "
        "The offer stays off and does not come back on by itself.\n\n"
        "Once you have fixed the cause, turn the offer back on from the offers "
        f"page of your provider portal:\n{portal_url}"
    )

    esc_offer_id = html.escape(offer.offer_id, quote=True)
    esc_model = html.escape(offer.model, quote=True)
    esc_grade = html.escape(offer.grade, quote=True)
    esc_failed_phrase = html.escape(failed_phrase, quote=True)
    esc_window = html.escape(window_text, quote=True)
    esc_last_status = html.escape(str(pause.last_status_code), quote=True)
    esc_status_list = html.escape(status_list, quote=True)
    esc_account_sentence = html.escape(account_sentence, quote=True)
    esc_portal_url = html.escape(portal_url, quote=True)

    html_body = (
        f"<p>Pool turned off your offer <code>{esc_offer_id}</code> for "
        f"<strong>{esc_model}</strong> (grade: {esc_grade}) because requests to it failed.</p>"
        f"<p>What we saw: {esc_failed_phrase} in the last {esc_window}. "
        f"The most recent failure returned HTTP {esc_last_status}. "
        f"HTTP statuses seen: {esc_status_list}.{esc_account_sentence}</p>"
        "<p>Pool has stopped sending work to this offer. "
        "The offer stays off and does not come back on by itself.</p>"
        "<p>Once you have fixed the cause, turn the offer back on from the offers "
        f'page of your provider portal: <a href="{esc_portal_url}">{esc_portal_url}</a>.</p>'
    )
    return EmailMessage(
        to=to,
        subject=subject,
        text_body=text_body,
        html_body=html_body,
        mail_class="pool_offer_paused",
        sender_profile="alerts",
    )


def email_overload_pause(
    settings: Settings,
    pause: OverloadPause,
    offer: Offer,
    progress: AnnounceProgress,
    *,
    store: OverloadRecipientStore,
) -> AnnounceOutcome:
    """Email everyone with access to the offer's provider, recording progress per user."""
    email_service = get_email_service(settings)
    grants = store.list_provider_access_for_provider(offer.provider)
    recipients: list[tuple[str, str]] = []
    seen: set[str] = set()
    for grant in grants:
        user = store.get_user(grant.user_id)
        if user is None:
            continue
        raw_email = (user.email or "").strip()
        if not raw_email:
            continue
        if not user.email_verified:
            continue
        if user.disabled or user.suspended or user.account_closed_at:
            continue
        normalized = raw_email.lower()
        if normalized in seen:
            continue
        seen.add(normalized)
        if not email_service.can_receive_product_email(raw_email):
            continue
        recipients.append((user.id, raw_email))

    if not recipients:
        logger.error(
            "auction_overload.announce_no_recipients offer_id=%s provider=%s",
            offer.offer_id,
            offer.provider,
        )
        return AnnounceOutcome(recipients=0, sent=0, outstanding=0)

    already_sent = progress.already_sent()
    portal_url = f"https://{settings.trusted_domain}/provider/{offer.provider}"
    sent = 0
    outstanding = 0
    timed_out = False
    stopped = False
    for user_id, address in recipients:
        if user_id in already_sent:
            continue
        if stopped:
            outstanding += 1
            continue
        if timed_out or progress.out_of_time():
            timed_out = True
            outstanding += 1
            continue
        if not progress.still_owed():
            stopped = True
            logger.info(
                "auction_overload.announce_stopped offer_id=%s pause_id=%d reason=no_longer_owed",
                offer.offer_id,
                pause.pause_id,
            )
            outstanding += 1
            continue
        message = build_overload_pause_email(
            to=address,
            offer=offer,
            pause=pause,
            portal_url=portal_url,
        )
        delivered = False
        try:
            delivered = bool(email_service.send(message))
        except Exception as exc:
            logger.error(
                "auction_overload.announce_send_failed offer_id=%s pause_id=%d provider=%s error_type=%s",
                offer.offer_id,
                pause.pause_id,
                offer.provider,
                type(exc).__name__,
            )
        else:
            if not delivered:
                logger.error(
                    "auction_overload.announce_not_sent offer_id=%s pause_id=%d reason=send_returned_false",
                    offer.offer_id,
                    pause.pause_id,
                )
        if delivered:
            progress.record_sent(user_id)
            sent += 1
        else:
            outstanding += 1
    if timed_out:
        logger.error(
            "auction_overload.announce_out_of_time offer_id=%s pause_id=%d sent=%d outstanding=%d",
            offer.offer_id,
            pause.pause_id,
            sent,
            outstanding,
        )
    return AnnounceOutcome(
        recipients=len(recipients),
        sent=sent,
        outstanding=outstanding,
    )


def email_delivery_available(settings: Settings) -> bool:
    """Return True when this process's email service is able to send alerts."""
    return alert_sender_configured(settings) and bool(get_email_service(settings).enabled)


def watch_for(settings: Settings, service: AuctionService) -> OverloadWatch:
    """Build an ``OverloadWatch`` wired to ``service`` using ``settings``."""
    return OverloadWatch(
        book=service.book,
        pool=service.book_pool,
        threshold=settings.auction_overload_reports,
        window_seconds=settings.auction_overload_window_seconds,
        counted_statuses=settings.auction_overload_status_set,
        timed=True,
    )


def announce_for(settings: Settings, *, store: OverloadRecipientStore) -> Announce:
    """Build the ``Announce`` callable that emails a provider's portal recipients."""
    return lambda pause, offer, progress: email_overload_pause(
        settings, pause, offer, progress, store=store
    )
