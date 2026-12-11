"""Buyer usage records and token-split log for Pool (token auction) grants.

``AuctionBook`` stores only a grant's weighted token total; the three raw counts
(uncached input, output, cached input) that the gateway reports at settlement
are stored in ``auction_grant_usage`` through ``GrantUsageLog`` and read back
by ``BuyerUsageRecorder`` when the ledger worker applies the grant's charge.
"""

from __future__ import annotations

import hashlib
import logging
import re
from dataclasses import dataclass
from datetime import UTC
from typing import Any, Protocol

import psycopg
from psycopg_pool import ConnectionPool

from trusted_router.prepaid_usage import POOL_PROVIDER, pool_provider_name
from trusted_router.storage_models import Generation
from trusted_router.token_auction import plain_grade, pricing
from trusted_router.token_auction.book import Grant, LedgerInstruction, Offer, Order
from trusted_router.token_auction.ledger import LedgerError
from trusted_router.types import UsageType

logger = logging.getLogger(__name__)

# The generation id column is 128 characters on the narrowest store.
MAX_GENERATION_ID_CHARS = 128
_BOOK_ID_RE = re.compile(r"\A[0-9a-f]{12}\Z")
# The only characters the prepaid usage store accepts in a generation id.
_SAFE_GRANT_ID_RE = re.compile(r"\A[A-Za-z0-9._:-]+\Z")


def grant_generation_id(book_id: str, grant_id: str) -> str:
    """Build a stable, bounded usage-record id for ``(book_id, grant_id)``."""
    if not isinstance(book_id, str) or _BOOK_ID_RE.fullmatch(book_id) is None:
        raise ValueError("book_id must be 12 lowercase hex characters")
    if not isinstance(grant_id, str) or not grant_id:
        raise ValueError("grant_id must be a non-empty string")
    direct = f"pool-{book_id}-{grant_id}"
    if len(direct) <= MAX_GENERATION_ID_CHARS and _SAFE_GRANT_ID_RE.fullmatch(grant_id) is not None:
        return direct
    digest = hashlib.sha256(grant_id.encode("utf-8")).hexdigest()
    return f"pool-{book_id}-{digest}"


@dataclass(frozen=True, slots=True)
class TokenSplit:
    """Raw token breakdown reported by the gateway for a grant."""

    input_tokens: int
    output_tokens: int
    cached_tokens: int


class GrantUsageReader(Protocol):
    """Read-only surface of ``GrantUsageLog`` used by ``BuyerUsageRecorder``."""

    def find(self, grant_id: str, weighted_tokens: int) -> TokenSplit | None: ...


class OfferReader(Protocol):
    """Minimal ``AuctionBook`` read surface used by ``BuyerUsageRecorder``."""

    def get_offer(self, offer_id: str) -> Offer | None: ...


class PrepaidUsageStore(Protocol):
    """Store surface that records prepaid buyer usage idempotently."""

    def record_prepaid_generation(self, generation: Generation) -> bool: ...


class GrantUsageLog:
    """Reads and writes raw token splits in ``auction_grant_usage``."""

    def __init__(self, pool: ConnectionPool[Any]) -> None:
        self._pool = pool

    def remember_in(
        self,
        conn: psycopg.Connection[Any],
        grant_id: str,
        *,
        input_tokens: int,
        output_tokens: int,
        cached_tokens: int = 0,
    ) -> None:
        """Record a settled grant's raw token split inside the settlement transaction.

        Executes one ``INSERT ... ON CONFLICT (grant_id) DO NOTHING`` on
        ``conn`` so the split commits atomically with the settlement the book
        accepted and rolls back if the settlement is refused or fails.
        """
        units = pricing.weighted_tokens(
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cached_tokens=cached_tokens,
        )
        if units > pricing.MAX_WEIGHTED_TOKENS:
            raise ValueError("more weighted tokens than one grant can carry")
        conn.execute(
            """
            INSERT INTO auction_grant_usage (
                grant_id, weighted_tokens, input_tokens, output_tokens, cached_tokens
            )
            VALUES (%s, %s, %s, %s, %s)
            ON CONFLICT (grant_id) DO NOTHING
            """,
            [grant_id, units, input_tokens, output_tokens, cached_tokens],
        )

    def find(self, grant_id: str, weighted_tokens: int) -> TokenSplit | None:
        """Return the stored token split for ``(grant_id, weighted_tokens)``, or None."""
        with self._pool.connection() as conn, conn.transaction():
            row = conn.execute(
                """
                SELECT input_tokens, output_tokens, cached_tokens
                FROM auction_grant_usage
                WHERE grant_id = %s AND weighted_tokens = %s
                """,
                [grant_id, weighted_tokens],
            ).fetchone()
            if row is None:
                return None
            return TokenSplit(
                input_tokens=int(row[0]),
                output_tokens=int(row[1]),
                cached_tokens=int(row[2]),
            )


def build_buyer_generation(
    *,
    book_id: str,
    order: Order,
    grant: Grant,
    offer: Offer,
    split: TokenSplit | None,
    charged_microdollars: int,
) -> Generation:
    """Build the buyer's ``Generation`` usage record for a charged grant."""
    revealed_name: str | None = None
    if offer.reveal_provider:
        from trusted_router.catalog_data import PROVIDERS

        catalog_provider = PROVIDERS.get(offer.provider)
        revealed_name = catalog_provider.name if catalog_provider is not None else offer.provider

    if split is not None:
        tokens_prompt = split.input_tokens + split.cached_tokens
        cached_input_tokens = split.cached_tokens
        tokens_completion = split.output_tokens
        usage_estimated = False
    else:
        tokens_prompt = (grant.weighted_tokens + 9) // 10
        cached_input_tokens = 0
        tokens_completion = 0
        usage_estimated = True

    created_at = (
        grant.updated_at.astimezone(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    )
    return Generation(
        id=grant_generation_id(book_id, grant.grant_id),
        request_id=grant.grant_id,
        workspace_id=order.owner,
        key_hash=order.api_key_hash,
        model=offer.model,
        requested_model=f"trustedrouter/{plain_grade(order.grade)}",
        provider=POOL_PROVIDER,
        provider_name=pool_provider_name(revealed_name),
        app="",
        usage_type=UsageType.CREDITS,
        total_cost_microdollars=charged_microdollars,
        tokens_prompt=tokens_prompt,
        cached_input_tokens=cached_input_tokens,
        tokens_completion=tokens_completion,
        usage_estimated=usage_estimated,
        speed_tokens_per_second=0.0,
        finish_reason="stop",
        status="success",
        streamed=False,
        created_at=created_at,
    )


class BuyerUsageRecorder:
    """``on_charge`` hook that records one buyer usage ``Generation`` per charged grant."""

    def __init__(
        self,
        book: OfferReader,
        usage_log: GrantUsageReader,
        store: PrepaidUsageStore,
    ) -> None:
        self._book = book
        self._usage_log = usage_log
        self._store = store

    def __call__(
        self,
        instruction: LedgerInstruction,
        grant: Grant,
        order: Order,
        book_id: str,
    ) -> None:
        if instruction.amount_microdollars == 0:
            return
        offer = self._book.get_offer(grant.offer_id)
        if offer is None:
            raise LedgerError("store_error", cause_type="AuctionOfferMissing")
        split = self._usage_log.find(grant.grant_id, grant.weighted_tokens)
        if split is None:
            logger.warning(
                "auction_usage.split_missing grant_id=%s weighted_tokens=%d",
                grant.grant_id,
                grant.weighted_tokens,
            )
        generation = build_buyer_generation(
            book_id=book_id,
            order=order,
            grant=grant,
            offer=offer,
            split=split,
            charged_microdollars=instruction.amount_microdollars,
        )
        self._store.record_prepaid_generation(generation)
