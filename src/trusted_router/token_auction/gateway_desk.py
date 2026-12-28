"""Gateway-facing auction operations without HTTP concerns.

Wraps ``AuctionBook``, ``GrantUsageLog``, and per-order ledger application into
the seven non-overload operations consumed by ``routes/internal/auction.py``.
Raises ``AuctionBook``'s own exceptions (``NotFoundError``, ``ConflictError``,
``RuleError``, ``BookStopped``) plus ``IndexUnavailable``, ``OrderNotFound`` (status and cancel,
after the book was read) and ``OrderOutcomeUnknown`` (a registration that
failed once the order may rest in the book), so HTTP routes maintain one
mapping.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, NoReturn, Protocol, runtime_checkable

from psycopg_pool import ConnectionPool, PoolClosed, PoolTimeout, TooManyRequests

from trusted_router.token_auction import pricing
from trusted_router.token_auction.book import (
    MAX_CLAIM_LIMIT,
    MAX_LEASE_SECONDS,
    AuctionError,
    BookStopped,
    ConflictError,
    Grant,
    InstantResult,
    KeyHoldUnavailable,
    NotFoundError,
    Offer,
    Order,
    ReadyOrder,
    RuleError,
)
from trusted_router.token_auction.lifecycle import (
    BOOK_STATUSES,
    GrantStatus,
    OnDeadline,
    OrderStatus,
    is_whole,
)
from trusted_router.token_auction.service import AuctionService, AuctionUnavailable
from trusted_router.token_auction.usage import GrantUsageLog

if TYPE_CHECKING:
    from collections.abc import Sequence

    import psycopg

logger = logging.getLogger(__name__)


class IndexUnavailable(AuctionError):
    """Raised when a grade has no fresh, valid index level to price a new order."""


class OrderNotFound(NotFoundError):
    """Raised after reading the book when it holds no such order of the caller's.

    To read an order's status, the caller is a workspace. To cancel an order,
    it is the API key that placed it.
    """


class OrderOutcomeUnknown(Exception):
    """Raised when a registration fails after the caller's order may rest in the book."""

    def __init__(self, order_id: str) -> None:
        self.order_id = order_id
        super().__init__(f"outcome unknown for order {order_id!r}")


_POOL_CHECKOUT_ERRORS = (PoolTimeout, PoolClosed, TooManyRequests)


def _raise_outcome_unknown(order_id: str, step: str, exc: Exception) -> NoReturn:
    logger.error(
        "auction_desk.register_outcome_unknown order_id=%s step=%s error_type=%s",
        order_id,
        step,
        type(exc).__name__,
    )
    raise OrderOutcomeUnknown(order_id) from None


@dataclass(frozen=True, slots=True)
class RegisteredOrder:
    """Result of ``GatewayDesk.register_order``."""

    order: Order
    created: bool


@dataclass(frozen=True, slots=True)
class ClaimedGrant:
    """One claimed grant paired with the offer metadata the gateway needs to run it."""

    grant: Grant
    model: str
    provider: str
    reveal_provider: bool


@dataclass(frozen=True, slots=True)
class SettledGrant:
    """Result of ``GatewayDesk.settle_grant`` with the charge's provider/fee split."""

    grant: Grant
    provider_microdollars: int
    fee_microdollars: int


class DeskBook(Protocol):
    """``AuctionBook`` methods consumed by ``GatewayDesk``."""

    def get_order(self, order_id: str) -> Order | None: ...

    def place_order(
        self,
        *,
        order_id: str,
        grade: str,
        owner: str,
        batch_id: str,
        limit_price: int,
        quantity: int,
        hold_microdollars: int,
        lifetime_seconds: int,
        limit_bps: int | None = None,
        on_deadline: OnDeadline = OnDeadline.SPOT,
        api_key_hash: str = "",
        instant: bool = False,
        key_limits: bool = False,
    ) -> Order: ...

    def cancel_order(self, order_id: str) -> Order: ...

    def key_holds_ready(self) -> bool: ...

    def fill_instant(
        self,
        order_id: str,
        *,
        index_level: int | None = None,
        expire_only: bool = False,
    ) -> InstantResult: ...

    def ready_orders(
        self,
        *,
        limit: int = 100,
        after_order_id: str | None = None,
    ) -> tuple[ReadyOrder, ...]: ...

    def list_order_grants(self, order_id: str) -> tuple[Grant, ...]: ...

    def claim_grants(
        self,
        gateway_id: str,
        *,
        limit: int = 1,
        lease_seconds: int = 300,
        grade: str | None = None,
        order_id: str | None = None,
        admit: Callable[[psycopg.Connection[Any]], int] | None = None,
    ) -> tuple[Grant, ...]: ...

    def get_offer(self, offer_id: str) -> Offer | None: ...

    def renew_lease(
        self,
        grant_id: str,
        gateway_id: str,
        *,
        lease_seconds: int = 300,
    ) -> Grant: ...

    def get_grant(self, grant_id: str) -> Grant | None: ...

    def settle_grant(
        self,
        grant_id: str,
        gateway_id: str,
        *,
        delivered_quantity: int,
        input_tokens: int,
        output_tokens: int,
        cached_tokens: int = 0,
        fee_bps: int,
        on_settled: Callable[[psycopg.Connection[Any], Grant], None] | None = None,
    ) -> Grant: ...


class GrantUsageWriter(Protocol):
    """Write surface of ``GrantUsageLog`` used by ``GatewayDesk``."""

    def remember_in(
        self,
        conn: psycopg.Connection[Any],
        grant_id: str,
        *,
        input_tokens: int,
        output_tokens: int,
        cached_tokens: int = 0,
    ) -> None: ...


@runtime_checkable
class _OrderLedgerApplier(Protocol):
    def apply(self, order_id: str) -> object: ...


def ceiling_price(index_level: object, limit_bps: int) -> int:
    """Resolve ``limit_bps`` of ``index_level`` into an order's ceiling price.

    An invalid or out-of-range index level raises ``IndexUnavailable`` (never
    blamed on the buyer). An invalid ``limit_bps`` or a resolved price above
    ``pricing.MAX_PRICE`` raises ``RuleError``.
    """
    if (
        not is_whole(index_level)
        or not isinstance(index_level, int)
        or not 1 <= index_level <= pricing.MAX_INDEX_LEVEL
    ):
        raise IndexUnavailable("grade index level is unavailable")
    try:
        ceiling = pricing.price_at(index_level, limit_bps)
    except ValueError as exc:
        raise RuleError(str(exc)) from exc
    if ceiling > pricing.MAX_PRICE:
        raise RuleError("resolved ceiling price exceeds MAX_PRICE")
    return ceiling


def order_hold(ceiling: int, requests: Iterable[tuple[int, int]]) -> int:
    """Size an order's worst-case hold at ``ceiling`` using ``pricing``."""
    try:
        return pricing.order_hold_microdollars(ceiling, requests)
    except ValueError as exc:
        raise RuleError(str(exc)) from exc


# Pool Instant needs the work now, so what its solo round does not match runs
# at once at the ordinary price: an Instant order cannot choose "cancel". With
# "cancel", a missed solo round would run and charge nothing, so a buyer could
# probe the book's prices (the Instant floor, clearing.instant_floor) for free.
INSTANT_NEEDS_SPOT_MESSAGE = (
    'an Instant batch must use on_deadline "spot": what it does not match '
    "runs at once at the ordinary price"
)


def _coerce_on_deadline(value: OnDeadline | str) -> OnDeadline:
    if isinstance(value, OnDeadline):
        return value
    if isinstance(value, str):
        try:
            return OnDeadline(value)
        except ValueError as exc:
            raise RuleError(f"on_deadline must be 'spot' or 'cancel', got {value!r}") from exc
    raise RuleError("on_deadline must be an OnDeadline member")


def _error_type_name(exc: BaseException) -> str:
    error_type = getattr(exc, "error_type", None)
    if isinstance(error_type, str) and error_type:
        return error_type
    return type(exc).__name__


def _instant_step_applies(order: Order) -> bool:
    """An Instant order that the solo step still has to end.

    It has open work to match, or the minute's round matched it whole before
    the solo step and its work is still granted.
    """
    state = order.state
    if state.status in BOOK_STATUSES and state.open > 0:
        return True
    return state.status is OrderStatus.FILLED and not state.is_final


def _order_is_ended(order: Order) -> bool:
    return order.state.is_final or order.state.status in (
        OrderStatus.CANCELED,
        OrderStatus.EXPIRED,
        OrderStatus.REJECTED,
    )


class GatewayDesk:
    """Executes the gateway's Pool operations against explicit collaborators."""

    def __init__(
        self,
        *,
        book: DeskBook,
        pool: ConnectionPool[Any],
        apply_ledger: Callable[[str], object],
        index_level: Callable[[str], int | None],
        grades: Sequence[str],
        fee_bps: int,
        usage_log: GrantUsageWriter | None = None,
        require_verified: Callable[[], None] | None = None,
        rounds_paused: Callable[[], bool] | None = None,
    ) -> None:
        self._book = book
        self._pool = pool
        self._usage_log: GrantUsageWriter = (
            usage_log if usage_log is not None else GrantUsageLog(pool)
        )
        self._apply_ledger = apply_ledger
        self._index_level = index_level
        self._require_verified = require_verified
        self._rounds_paused = rounds_paused
        self.grades: tuple[str, ...] = tuple(grades)
        self.fee_bps = fee_bps

    def key_holds_ready(self) -> bool:
        """Whether orders are held against their keys' limits
        (``AuctionBook.key_holds_ready``)."""
        return self._book.key_holds_ready()

    def _apply_ledger_now(self, order_id: str) -> None:
        """Apply pending ledger instructions for ``order_id`` without failing the call.

        A book that no recent run of the round job has verified moves no money,
        because it may have been put back to an earlier moment since: the
        instructions wait in the book, and the next run that verifies it
        applies them.
        """
        try:
            if self._require_verified is not None:
                self._require_verified()
            self._apply_ledger(order_id)
        except BookStopped as exc:
            logger.warning(
                "auction_desk.ledger_waits order_id=%s reason=%s", order_id, exc.reason
            )
        except Exception as exc:
            logger.error(
                "auction_desk.apply_ledger_failed order_id=%s error_type=%s",
                order_id,
                type(exc).__name__,
            )

    def _refuse_new_order(self, order_id: str, owner: str, refusal: BookStopped) -> NoReturn:
        """Pass on the refusal of a new order, unless the order rests in the book after all.

        Another call for the same order may have placed it since this one
        looked it up. The refusal would then read as final for an order that
        holds the buyer's money.
        """
        try:
            placed = self._book.get_order(order_id)
        except Exception as exc:
            _raise_outcome_unknown(order_id, "raced_read", exc)
        if placed is not None and placed.owner == owner:
            _raise_outcome_unknown(order_id, "raced_stop", refusal)
        raise refusal

    def _record_registration(self, order_id: str) -> bool:
        with self._pool.connection() as conn, conn.transaction():
            reg_row = conn.execute(
                """
                INSERT INTO auction_order_registrations (order_id)
                VALUES (%s)
                ON CONFLICT (order_id) DO NOTHING
                RETURNING order_id
                """,
                [order_id],
            ).fetchone()
        return reg_row is not None

    def _require_owned_order(self, order_id: str, owner: str) -> Order:
        order = self._book.get_order(order_id)
        if order is None or order.owner != owner:
            raise OrderNotFound(f"order {order_id!r} does not exist")
        return order

    def register_order(
        self,
        *,
        order_id: str,
        batch_id: str,
        owner: str,
        api_key_hash: str,
        grade: str,
        limit_bps: int,
        lifetime_seconds: int,
        on_deadline: OnDeadline | str,
        requests: Iterable[tuple[int, int]],
        instant: bool = False,
        key_limits: bool = False,
    ) -> RegisteredOrder:
        """Place an order (or replay an existing one) and attempt its hold at once.

        ``key_limits`` says the placing key has spend limits the hold must
        count against (``AuctionBook.place_order``).

        On a replay, the replayed request list is sized at the ceiling the
        order was originally placed with and checked by ``book.place_order``
        against the stored parameters. Because the book stores only the request
        count and total hold rather than individual requests, two request lists
        with the same length and the same hold are indistinguishable to replay
        comparison and are treated as the same order.

        A new order with ``instant`` true must have ``on_deadline`` "spot"
        (``RuleError`` otherwise, before anything is placed), and is placed as
        an Instant order, which another call's solo step may match. When ``instant``
        is true, the order's ``on_deadline`` is "spot", and the order is open
        after the hold step, runs a solo round via ``book.fill_instant`` with
        the grade's current index level; a replayed order placed with
        "cancel" gets no solo round. Any failure in the solo step is logged without error text
        and swallowed so registration still returns the open order as it is.
        """
        if not isinstance(instant, bool):
            raise RuleError("instant must be a boolean")
        deadline_rule = _coerce_on_deadline(on_deadline)
        request_pairs = tuple(requests)

        existing = self._book.get_order(order_id)
        if existing is not None and existing.owner != owner:
            raise NotFoundError(f"order {order_id!r} does not exist")
        if existing is None:
            if instant and deadline_rule is OnDeadline.CANCEL:
                raise RuleError(INSTANT_NEEDS_SPOT_MESSAGE)
            if self._require_verified is not None:
                try:
                    self._require_verified()
                except BookStopped as exc:
                    self._refuse_new_order(order_id, owner, exc)
            if grade not in self.grades:
                raise RuleError(f"grade {grade!r} is not tradable")
            level = self._index_level(grade)
            if level is None:
                raise IndexUnavailable(f"index level unavailable for grade {grade!r}")
            ceiling = ceiling_price(level, limit_bps)
            hold = order_hold(ceiling, request_pairs)
            try:
                order = self._book.place_order(
                    order_id=order_id,
                    grade=grade,
                    owner=owner,
                    batch_id=batch_id,
                    limit_price=ceiling,
                    limit_bps=limit_bps,
                    quantity=len(request_pairs),
                    hold_microdollars=hold,
                    lifetime_seconds=lifetime_seconds,
                    on_deadline=deadline_rule,
                    api_key_hash=api_key_hash,
                    instant=instant,
                    key_limits=key_limits,
                )
            except NotFoundError as exc:
                raise RuleError(str(exc)) from exc
            except (RuleError, KeyHoldUnavailable):
                raise  # KeyHoldUnavailable: rolled back, nothing placed
            except ConflictError:
                try:
                    raced = self._book.get_order(order_id)
                except Exception as raced_exc:
                    _raise_outcome_unknown(order_id, "raced_read", raced_exc)
                if raced is None:
                    raise
                if raced.owner != owner:
                    raise NotFoundError(f"order {order_id!r} does not exist") from None
                existing = raced
            except BookStopped as exc:
                self._refuse_new_order(order_id, owner, exc)
            except _POOL_CHECKOUT_ERRORS:
                raise
            except Exception as exc:
                _raise_outcome_unknown(order_id, "place", exc)

        if existing is not None:
            try:
                replay_hold = order_hold(existing.limit_price, request_pairs)
            except RuleError as exc:
                raise ConflictError(
                    f"order {order_id!r} already exists with different parameters"
                ) from exc
            try:
                order = self._book.place_order(
                    order_id=order_id,
                    grade=grade,
                    owner=owner,
                    batch_id=batch_id,
                    limit_price=existing.limit_price,
                    limit_bps=limit_bps,
                    quantity=len(request_pairs),
                    hold_microdollars=replay_hold,
                    lifetime_seconds=lifetime_seconds,
                    on_deadline=deadline_rule,
                    api_key_hash=api_key_hash,
                )
            except (NotFoundError, RuleError, ConflictError):
                raise
            except Exception as exc:
                _raise_outcome_unknown(order_id, "replay", exc)

        try:
            created = self._record_registration(order.order_id)
        except Exception as exc:
            _raise_outcome_unknown(order.order_id, "registration", exc)

        refreshed_final = False
        if order.state.status is OrderStatus.PENDING_NEW:
            self._apply_ledger_now(order.order_id)
            try:
                refreshed = self._book.get_order(order.order_id)
            except Exception as exc:
                logger.error(
                    "auction_desk.refresh_failed order_id=%s error_type=%s",
                    order.order_id,
                    type(exc).__name__,
                )
            else:
                if refreshed is not None:
                    order = refreshed
                    refreshed_final = refreshed.state.is_final

        if instant and order.on_deadline is OnDeadline.SPOT and refreshed_final:
            # Another call's solo step matched and ended the order between its
            # hold, applied just above, and the read after it. Its release
            # waits in the book.
            self._apply_ledger_now(order.order_id)
        elif instant and order.on_deadline is OnDeadline.SPOT and _instant_step_applies(order):
            skip_solo = False
            expire_only = False
            if self._require_verified is not None:
                try:
                    self._require_verified()
                except BookStopped as exc:
                    logger.warning(
                        "auction_desk.instant_skipped order_id=%s reason=%s",
                        order.order_id,
                        exc.reason,
                    )
                    skip_solo = True
                except Exception as exc:
                    logger.error(
                        "auction_desk.instant_failed order_id=%s error_type=%s",
                        order.order_id,
                        type(exc).__name__,
                    )
                    skip_solo = True

            if not skip_solo and self._rounds_paused is not None:
                try:
                    paused = self._rounds_paused()
                    if not isinstance(paused, bool):
                        raise TypeError("rounds_paused must return a bool")
                except Exception as exc:
                    expire_only = True
                    logger.error(
                        "auction_desk.instant_skipped order_id=%s reason=pause_unreadable error_type=%s",
                        order.order_id,
                        _error_type_name(exc),
                    )
                else:
                    if paused:
                        expire_only = True
                        logger.warning(
                            "auction_desk.instant_skipped order_id=%s reason=paused",
                            order.order_id,
                        )

            if not skip_solo:
                try:
                    instant_result = self._book.fill_instant(
                        order.order_id,
                        index_level=None if expire_only else self._index_level(order.grade),
                        expire_only=expire_only,
                    )
                except Exception as exc:
                    logger.error(
                        "auction_desk.instant_failed order_id=%s error_type=%s",
                        order.order_id,
                        type(exc).__name__,
                    )
                else:
                    order = instant_result.order
                    # The step ended the order, in this call or in another
                    # call's step since the order was read above: either way a
                    # final order's release waits in the book.
                    if order.state.is_final:
                        self._apply_ledger_now(order.order_id)

        return RegisteredOrder(order=order, created=created)

    def cancel_order(self, *, order_id: str, owner: str, api_key_hash: str) -> Order:
        """Cancel an order of this API key idempotently and apply its release at once.

        An order that another key placed, one of the same workspace included,
        is answered like one that does not exist, and nothing changes.
        """
        order = self._require_owned_order(order_id, owner)
        if order.api_key_hash != api_key_hash:
            raise OrderNotFound(f"order {order_id!r} does not exist")
        if _order_is_ended(order):
            return order
        try:
            canceled = self._book.cancel_order(order_id)
        except RuleError:
            reread = self._book.get_order(order_id)
            if reread is not None and reread.owner == owner and _order_is_ended(reread):
                return reread
            raise
        self._apply_ledger_now(canceled.order_id)
        return canceled

    def order_status(self, *, order_id: str, owner: str) -> Order:
        """Return an owned order's current state."""
        return self._require_owned_order(order_id, owner)

    def ready_orders(
        self,
        *,
        limit: int,
        after_order_id: str | None = None,
    ) -> tuple[ReadyOrder, ...]:
        """Return orders with at least one offered grant, ordered by ``order_id``."""
        return self._book.ready_orders(limit=limit, after_order_id=after_order_id)

    def claim_grants(
        self,
        *,
        order_id: str,
        gateway_id: str,
        limit: int,
        lease_seconds: int,
    ) -> tuple[ClaimedGrant, ...]:
        """Return up to ``limit`` claimed grants for ``order_id``, replaying held ones first."""
        if not isinstance(gateway_id, str) or not gateway_id:
            raise RuleError("gateway_id must be a non-empty string")
        if not is_whole(limit) or not 1 <= limit <= MAX_CLAIM_LIMIT:
            raise RuleError(f"limit must be between 1 and {MAX_CLAIM_LIMIT}")
        if not is_whole(lease_seconds) or not 1 <= lease_seconds <= MAX_LEASE_SECONDS:
            raise RuleError(f"lease_seconds must be between 1 and {MAX_LEASE_SECONDS}")
        if self._require_verified is not None:
            self._require_verified()

        order = self._book.get_order(order_id)
        if order is None:
            raise NotFoundError(f"order {order_id!r} does not exist")

        def _admit(conn: psycopg.Connection[Any]) -> int:
            conn.execute(
                "SELECT pg_advisory_xact_lock("
                "hashtextextended('auction_claim:' || 'auction_orders'::regclass::oid::text || ':' || %s, 0)"
                ")",
                [order_id],
            )
            rows = conn.execute(
                """
                SELECT grant_id, claimed_by
                FROM auction_grants
                WHERE order_id = %s AND status = 'claimed'
                """,
                [order_id],
            ).fetchall()
            for _grant_id, claimed_by in rows:
                if claimed_by != gateway_id:
                    raise NotFoundError(f"order {order_id!r} does not exist")
            return limit - len(rows)

        self._book.claim_grants(
            gateway_id,
            limit=limit,
            lease_seconds=lease_seconds,
            order_id=order_id,
            admit=_admit,
        )

        held = sorted(
            (
                grant
                for grant in self._book.list_order_grants(order_id)
                if grant.status is GrantStatus.CLAIMED and grant.claimed_by == gateway_id
            ),
            key=lambda g: (g.created_at, g.grant_id),
        )[:limit]

        offers_by_id: dict[str, Offer] = {}
        claimed_grants: list[ClaimedGrant] = []
        for grant in held:
            offer = offers_by_id.get(grant.offer_id)
            if offer is None:
                fetched = self._book.get_offer(grant.offer_id)
                if fetched is None:
                    raise NotFoundError(f"offer {grant.offer_id!r} does not exist")
                offers_by_id[grant.offer_id] = fetched
                offer = fetched
            claimed_grants.append(
                ClaimedGrant(
                    grant=grant,
                    model=offer.model,
                    provider=offer.provider,
                    reveal_provider=offer.reveal_provider,
                )
            )
        return tuple(claimed_grants)

    def renew_grant(
        self,
        *,
        grant_id: str,
        gateway_id: str,
        lease_seconds: int,
    ) -> Grant:
        """Renew the lease on a grant claimed by ``gateway_id``."""
        try:
            return self._book.renew_lease(
                grant_id,
                gateway_id,
                lease_seconds=lease_seconds,
            )
        except ConflictError as exc:
            grant = self._book.get_grant(grant_id)
            if grant is not None and grant.status is GrantStatus.CLAIMED:
                if grant.claimed_by != gateway_id:
                    raise
                try:
                    return self._book.renew_lease(
                        grant_id,
                        gateway_id,
                        lease_seconds=lease_seconds,
                    )
                except ConflictError as second_exc:
                    reread = self._book.get_grant(grant_id)
                    if reread is not None and reread.status is GrantStatus.CLAIMED:
                        raise
                    status = reread.status.value if reread is not None else "missing"
                    raise RuleError(
                        f"grant {grant_id!r} is not claimed (status is {status})"
                    ) from second_exc
            status = grant.status.value if grant is not None else "missing"
            raise RuleError(
                f"grant {grant_id!r} is not claimed (status is {status})"
            ) from exc

    def settle_grant(
        self,
        *,
        grant_id: str,
        gateway_id: str,
        delivered_quantity: int,
        input_tokens: int,
        output_tokens: int,
        cached_tokens: int,
    ) -> SettledGrant:
        """Settle a grant, store its token split inside the settlement transaction, and apply the ledger."""
        grant = self._book.get_grant(grant_id)
        if grant is None or grant.claimed_by != gateway_id:
            raise NotFoundError(f"grant {grant_id!r} does not exist")

        def _remember_split(conn: psycopg.Connection[Any], settled_grant: Grant) -> None:
            if settled_grant.delivered_quantity > 0 and settled_grant.weighted_tokens > 0:
                self._usage_log.remember_in(
                    conn,
                    settled_grant.grant_id,
                    input_tokens=input_tokens,
                    output_tokens=output_tokens,
                    cached_tokens=cached_tokens,
                )

        settled = self._book.settle_grant(
            grant_id,
            gateway_id,
            delivered_quantity=delivered_quantity,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cached_tokens=cached_tokens,
            fee_bps=self.fee_bps,
            on_settled=_remember_split,
        )
        self._apply_ledger_now(settled.order_id)
        provider_microdollars, fee_microdollars = pricing.split_fee(
            settled.charged_microdollars,
            self.fee_bps,
        )
        return SettledGrant(
            grant=settled,
            provider_microdollars=provider_microdollars,
            fee_microdollars=fee_microdollars,
        )


def desk_for(service: AuctionService) -> GatewayDesk:
    """Build a ``GatewayDesk`` wired to ``service``."""
    worker = service.worker
    if not isinstance(worker, _OrderLedgerApplier):
        raise AuctionUnavailable("auction ledger worker does not support per-order apply")
    pool = service.book_pool
    service.open()
    return GatewayDesk(
        book=service.book,
        pool=pool,
        apply_ledger=worker.apply,
        index_level=service.index_level,
        grades=service.grades,
        fee_bps=service.fee_bps,
        require_verified=service.fence.require_verified,
        rounds_paused=service.fence.paused,
    )
