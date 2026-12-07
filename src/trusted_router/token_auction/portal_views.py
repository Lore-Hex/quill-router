"""Provider-portal read views over the token auction database.

Extends ``AuctionViews`` with three provider-scoped queries so the provider
portal can list a provider's active offers and scope a seller account's fills
and daily settled totals to one provider without altering ``views.py``.

Every method runs inside ``AuctionViews._read_tx`` (``SET TRANSACTION READ
ONLY`` with a transaction-local ``statement_timeout`` and no row locks).
"""

from __future__ import annotations

from datetime import datetime

from trusted_router.token_auction.book import Offer
from trusted_router.token_auction.views import (
    MAX_DAILY_DAYS,
    MAX_FILLS_LIMIT,
    MAX_OFFERS_LIMIT,
    AuctionViews,
    SellerDay,
    SellerFill,
    _offer_from_row,
    _require_bounded_int,
    _require_cursor,
    _require_identifier,
    _seller_day_from_row,
    _seller_fill_from_row,
)


class PortalViews(AuctionViews):
    """Read-only, provider-scoped queries for the Pool provider portal."""

    def offers_for_provider(
        self,
        provider: str,
        *,
        limit: int = 200,
    ) -> tuple[Offer, ...]:
        """Return up to ``limit`` non-withdrawn offers for ``provider``, ordered by ``(model, grade)``.

        Uses the partial unique index ``auction_offers_one_per_model`` on
        ``(provider, model, grade) WHERE status <> 'withdrawn'`` (limit
        1..500). Never returns withdrawn offers or offers belonging to any
        other provider.
        """
        _require_identifier(provider, "provider")
        _require_bounded_int(limit, "limit", minimum=1, maximum=MAX_OFFERS_LIMIT)

        with self._read_tx() as conn:
            rows = conn.execute(
                """
                SELECT offer_id, grade, owner, provider, model, status, paused_for,
                       limit_price, limit_bps, max_concurrency, in_flight, reveal_provider,
                       sequence, created_at, updated_at
                FROM auction_offers
                WHERE provider = %s
                  AND status <> 'withdrawn'
                ORDER BY model, grade
                LIMIT %s
                """,
                [provider, limit],
            ).fetchall()
            return tuple(_offer_from_row(row) for row in rows)

    def provider_fills(
        self,
        seller: str,
        provider: str,
        *,
        limit: int = 50,
        before: tuple[datetime, str] | None = None,
    ) -> tuple[SellerFill, ...]:
        """Return up to ``limit`` fills for ``seller`` on ``provider``, newest first.

        Ordered by ``(created_at DESC, grant_id DESC)``; pass the last row's
        ``(created_at, grant_id)`` as ``before`` to paginate (limit 1..200).
        Earnings and fees come from the grant's ``charge`` row in
        ``auction_ledger_outbox`` and are zero when no charge row exists.

        Never returns grants belonging to another seller or another provider,
        and never exposes ``buyer``, ``order_id``, ``batch_id``, or
        ``claimed_by``.
        """
        _require_identifier(seller, "seller")
        _require_identifier(provider, "provider")
        _require_bounded_int(limit, "limit", minimum=1, maximum=MAX_FILLS_LIMIT)
        cursor = _require_cursor(before, "before", "grant_id") if before is not None else None

        with self._read_tx() as conn:
            if cursor is None:
                rows = conn.execute(
                    """
                    SELECT g.grant_id, g.clear_id, g.grade, g.offer_id, g.model,
                           g.quantity, g.price, g.status, g.delivered_quantity,
                           g.weighted_tokens, g.charged_microdollars,
                           COALESCE(o.provider_microdollars, 0) AS earned_microdollars,
                           COALESCE(o.fee_microdollars, 0) AS fee_microdollars,
                           g.created_at, g.updated_at
                    FROM (
                        SELECT g.grant_id, g.clear_id, g.grade, g.offer_id, f.model,
                               g.quantity, g.price, g.status, g.delivered_quantity,
                               g.weighted_tokens, g.charged_microdollars,
                               g.created_at, g.updated_at
                        FROM auction_grants g
                        JOIN auction_offers f ON f.offer_id = g.offer_id
                        WHERE g.seller = %s
                          AND f.provider = %s
                        ORDER BY g.created_at DESC, g.grant_id DESC
                        LIMIT %s
                    ) g
                    LEFT JOIN auction_ledger_outbox o
                        ON o.grant_id = g.grant_id AND o.kind = 'charge'
                    ORDER BY g.created_at DESC, g.grant_id DESC
                    """,
                    [seller, provider, limit],
                ).fetchall()
            else:
                before_ts, before_grant_id = cursor
                rows = conn.execute(
                    """
                    SELECT g.grant_id, g.clear_id, g.grade, g.offer_id, g.model,
                           g.quantity, g.price, g.status, g.delivered_quantity,
                           g.weighted_tokens, g.charged_microdollars,
                           COALESCE(o.provider_microdollars, 0) AS earned_microdollars,
                           COALESCE(o.fee_microdollars, 0) AS fee_microdollars,
                           g.created_at, g.updated_at
                    FROM (
                        SELECT g.grant_id, g.clear_id, g.grade, g.offer_id, f.model,
                               g.quantity, g.price, g.status, g.delivered_quantity,
                               g.weighted_tokens, g.charged_microdollars,
                               g.created_at, g.updated_at
                        FROM auction_grants g
                        JOIN auction_offers f ON f.offer_id = g.offer_id
                        WHERE g.seller = %s
                          AND f.provider = %s
                          AND (g.created_at, g.grant_id) < (%s, %s)
                        ORDER BY g.created_at DESC, g.grant_id DESC
                        LIMIT %s
                    ) g
                    LEFT JOIN auction_ledger_outbox o
                        ON o.grant_id = g.grant_id AND o.kind = 'charge'
                    ORDER BY g.created_at DESC, g.grant_id DESC
                    """,
                    [seller, provider, before_ts, before_grant_id, limit],
                ).fetchall()
            return tuple(_seller_fill_from_row(row) for row in rows)

    def provider_daily(
        self,
        seller: str,
        provider: str,
        *,
        days: int = 30,
    ) -> tuple[SellerDay, ...]:
        """Return one UTC-day rollup per day with settled fills for ``seller`` on ``provider``.

        Covers the last ``days`` whole UTC days including today (1..92) by the
        database clock, newest first, assigning each settled grant to the UTC
        date of its ``updated_at``. Never includes other sellers' grants, other
        providers' grants, non-settled grants (offered, claimed, or lapsed),
        days with zero settled grants, or any buyer/order/gateway identity.
        """
        _require_identifier(seller, "seller")
        _require_identifier(provider, "provider")
        _require_bounded_int(days, "days", minimum=1, maximum=MAX_DAILY_DAYS)

        with self._read_tx() as conn:
            rows = conn.execute(
                """
                SELECT (g.updated_at AT TIME ZONE 'UTC')::date AS day,
                       COUNT(*) AS fills,
                       SUM(g.delivered_quantity) AS delivered_requests,
                       SUM(g.weighted_tokens) AS weighted_tokens,
                       SUM(g.charged_microdollars) AS charged_microdollars,
                       SUM(COALESCE(o.provider_microdollars, 0)) AS earned_microdollars,
                       SUM(COALESCE(o.fee_microdollars, 0)) AS fee_microdollars
                FROM auction_grants g
                JOIN auction_offers f ON f.offer_id = g.offer_id
                LEFT JOIN auction_ledger_outbox o
                    ON o.grant_id = g.grant_id AND o.kind = 'charge'
                WHERE g.seller = %s
                  AND f.provider = %s
                  AND g.status = 'settled'
                  AND g.updated_at >= (((now() AT TIME ZONE 'UTC')::date - %s)::timestamp AT TIME ZONE 'UTC')
                  AND g.updated_at < (((now() AT TIME ZONE 'UTC')::date + 1)::timestamp AT TIME ZONE 'UTC')
                GROUP BY 1
                ORDER BY 1 DESC
                """,
                [seller, provider, days - 1],
            ).fetchall()
            return tuple(_seller_day_from_row(row) for row in rows)
