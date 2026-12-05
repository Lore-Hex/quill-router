"""The exchange database refuses what the model forbids.

The file-level checks always run. The rest need a real PostgreSQL and follow
the suite's convention: they run where TR_CONFORMANCE_POSTGRES_DSN is set (CI
sets it) and skip elsewhere. Each run works in a schema of its own.
"""

from __future__ import annotations

import os
import re
import uuid
from collections.abc import Iterator
from itertools import product
from pathlib import Path

import psycopg
import pytest
from psycopg import errors

import trusted_router.spare_market as spare_market
from trusted_router.spare_market.lifecycle import (
    MAX_ORDER_REQUESTS,
    GrantStatus,
    LifecycleError,
    OfferStatus,
    OnDeadline,
    OrderState,
    OrderStatus,
)
from trusted_router.spare_market.pricing import (
    MAX_HOLD_MICRODOLLARS,
    MAX_INDEX_LEVEL,
    MAX_PERCENT_BPS,
    MAX_PRICE,
    MAX_WEIGHTED_TOKENS,
    TOKENS_PER_BILLION,
    split_fee,
    usage_cost_microdollars,
    weighted_tokens,
)

SCHEMA = Path(spare_market.__file__).with_name("schema.sql").read_text()


def _allowed(constraint: str) -> set[str]:
    """The quoted values of a named CHECK (... IN (...)) constraint."""
    match = re.search(rf"CONSTRAINT {constraint} CHECK \((\w+) IN \(([^)]*)\)\)", SCHEMA)
    assert match, f"{constraint} not found"
    return set(re.findall(r"'([^']+)'", match.group(2)))


def test_the_status_lists_are_the_ones_the_code_uses() -> None:
    assert _allowed("spare_orders_status") == {status.value for status in OrderStatus}
    assert _allowed("spare_offers_status") == {status.value for status in OfferStatus}
    assert _allowed("spare_grants_status") == {status.value for status in GrantStatus}
    assert _allowed("spare_orders_on_deadline") == {choice.value for choice in OnDeadline}


def _bound(constraint: str, column: str) -> int:
    """The upper bound a named CHECK puts on a column."""
    body = SCHEMA.split(f"CONSTRAINT {constraint} CHECK", 1)[1].split("CONSTRAINT", 1)[0]
    match = re.search(rf"\b{column} <= (\d+)", body)
    assert match, f"{constraint} does not bound {column}"
    return int(match.group(1))


def test_the_bounds_in_the_schema_are_the_ones_the_code_checks() -> None:
    assert _bound("spare_orders_limit_in_range", "limit_price") == MAX_PRICE
    assert _bound("spare_offers_limit_in_range", "limit_price") == MAX_PRICE
    assert _bound("spare_clears_price_in_range", "price") == MAX_PRICE
    assert _bound("spare_grants_delivery", "weighted_tokens") == MAX_WEIGHTED_TOKENS
    assert _bound("spare_orders_hold_in_range", "hold_microdollars") == MAX_HOLD_MICRODOLLARS
    assert _bound("spare_orders_limit_in_range", "limit_bps") == MAX_PERCENT_BPS
    assert _bound("spare_offers_limit_in_range", "limit_bps") == MAX_PERCENT_BPS
    assert _bound("spare_clears_index_in_range", "index_level") == MAX_INDEX_LEVEL
    assert _bound("spare_orders_quantities", "quantity") == MAX_ORDER_REQUESTS


def test_every_statement_can_be_applied_again() -> None:
    creates = re.findall(r"^CREATE [^\n]*", SCHEMA, flags=re.MULTILINE)

    assert len(creates) >= 15, "the pattern stopped finding the statements"
    for line in creates:
        assert "IF NOT EXISTS" in line or line.startswith("CREATE OR REPLACE"), line
    assert not re.search(r"^\s*(DROP|ALTER|TRUNCATE|DELETE)\b", SCHEMA, flags=re.MULTILINE)


# --- Against PostgreSQL -------------------------------------------------------


@pytest.fixture(scope="module")
def db() -> Iterator[psycopg.Connection]:
    dsn = os.environ.get("TR_CONFORMANCE_POSTGRES_DSN")
    if not dsn:
        pytest.skip("set TR_CONFORMANCE_POSTGRES_DSN to check the schema against PostgreSQL")
    schema = f"spare_test_{uuid.uuid4().hex}"
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute(f'CREATE SCHEMA "{schema}"')
        conn.execute(f'SET search_path TO "{schema}"')
        try:
            conn.execute(SCHEMA)
            conn.execute(SCHEMA)  # idempotent: a second start changes nothing
            conn.execute("INSERT INTO spare_grades (grade) VALUES ('B')")
            yield conn
        finally:
            conn.execute(f'DROP SCHEMA "{schema}" CASCADE')


def _order(db: psycopg.Connection, **columns: object) -> str:
    order_id = uuid.uuid4().hex
    row: dict[str, object] = {
        "order_id": order_id,
        "grade": "B",
        "owner": "ws-buyer",
        "batch_id": f"batch-{order_id}",
        "status": "new",
        "limit_price": 14_378_378,
        "limit_bps": 4000,
        "deadline": "2030-01-01T00:00:00Z",
        "quantity": 10,
        "open_quantity": 10,
        "hold_microdollars": 1_000_000,
    } | columns
    db.execute(
        f"INSERT INTO spare_orders ({', '.join(row)}) VALUES ({', '.join(['%s'] * len(row))})",  # noqa: S608
        list(row.values()),
    )
    return order_id


def _offer(db: psycopg.Connection, **columns: object) -> str:
    offer_id = uuid.uuid4().hex
    row: dict[str, object] = {
        "offer_id": offer_id,
        "grade": "B",
        "owner": "ws-provider",
        "provider": f"provider-{offer_id}",
        "model": "example/model",
        "limit_bps": 2500,
        "max_concurrency": 64,
    } | columns
    db.execute(
        f"INSERT INTO spare_offers ({', '.join(row)}) VALUES ({', '.join(['%s'] * len(row))})",  # noqa: S608
        list(row.values()),
    )
    return offer_id


def _round(db: psycopg.Connection, price: int = 14_378_378, grade: str = "B") -> int:
    clear_id = db.execute(
        "INSERT INTO spare_clears (grade, cleared_at, index_level, price, volume, demand_at_price, "
        "supply_at_price) VALUES (%s, clock_timestamp(), 133000000, %s, 5, 5, 64) RETURNING clear_id",
        [grade, price],
    ).fetchone()
    assert clear_id is not None
    return int(clear_id[0])


def _grant(db: psycopg.Connection, **columns: object) -> str:
    """A grant in grade B between the default buyer and provider, in a round of
    its own at the grant's price, unless told otherwise."""
    price = columns.get("price", 14_378_378)
    grant_id = uuid.uuid4().hex
    row: dict[str, object] = {
        "grant_id": grant_id,
        "clear_id": _round(db, price) if isinstance(price, int) and 0 < price <= MAX_PRICE else _round(db),
        "grade": "B",
        "order_id": _order(db),
        "buyer": "ws-buyer",
        "offer_id": _offer(db),
        "seller": "ws-provider",
        "quantity": 5,
        "price": price,
    } | columns
    db.execute(
        f"INSERT INTO spare_grants ({', '.join(row)}) VALUES ({', '.join(['%s'] * len(row))})",  # noqa: S608
        list(row.values()),
    )
    return grant_id


def _reachable_order_states(largest: int) -> set[tuple[str, int, int, int, int]]:
    """Every state the lifecycle model can reach for orders of up to ``largest`` units."""
    seen: set[OrderState] = set()
    frontier = [OrderState.received(quantity) for quantity in range(1, largest + 1)]
    while frontier:
        state = frontier.pop()
        if state in seen:
            continue
        seen.add(state)
        for step in ("funded", "rejected", "canceled", "expired"):
            try:
                frontier.append(getattr(state, step)())
            except LifecycleError:
                pass
        for step, amount in product(("filled", "delivered", "handed_back"), range(1, largest + 1)):
            try:
                frontier.append(getattr(state, step)(amount))
            except LifecycleError:
                pass
    return {(s.status.value, s.quantity, s.open, s.granted, s.done) for s in seen}


def test_the_database_stores_exactly_the_order_states_the_model_can_reach(db: psycopg.Connection) -> None:
    """Every (status, quantities) combination up to three units is tried: the
    table accepts a row if and only if the lifecycle model can produce it."""
    largest = 3
    reachable = _reachable_order_states(largest)
    amounts = range(largest + 1)

    stored = set()
    for status, quantity, open_, granted, done in product(
        [s.value for s in OrderStatus], range(1, largest + 1), amounts, amounts, amounts
    ):
        try:
            with db.transaction():
                _order(
                    db,
                    status=status,
                    quantity=quantity,
                    open_quantity=open_,
                    granted_quantity=granted,
                    done_quantity=done,
                )
        except errors.CheckViolation:
            continue
        stored.add((status, quantity, open_, granted, done))

    assert stored == reachable
    assert len(reachable) > 50


@pytest.mark.parametrize(
    ("columns", "constraint"),
    [
        ({"status": "open"}, "spare_orders_status"),
        ({"on_deadline": "retry"}, "spare_orders_on_deadline"),
        ({"limit_price": 0}, "spare_orders_limit_in_range"),
        ({"limit_price": MAX_PRICE + 1}, "spare_orders_limit_in_range"),
        ({"limit_bps": 0}, "spare_orders_limit_in_range"),
        ({"limit_bps": MAX_PERCENT_BPS + 1}, "spare_orders_limit_in_range"),
        ({"quantity": 0, "open_quantity": 0}, "spare_orders_quantities"),
        (
            {"quantity": MAX_ORDER_REQUESTS + 1, "open_quantity": MAX_ORDER_REQUESTS + 1},
            "spare_orders_quantities",
        ),
        ({"charged_microdollars": 1_000_001}, "spare_orders_charge_within_hold"),
        ({"charged_microdollars": -1}, "spare_orders_charge_within_hold"),
        ({"hold_microdollars": MAX_HOLD_MICRODOLLARS + 1}, "spare_orders_hold_in_range"),
    ],
)
def test_a_bad_order_is_refused(db: psycopg.Connection, columns: dict[str, object], constraint: str) -> None:
    with pytest.raises(errors.CheckViolation) as refused, db.transaction():
        _order(db, **columns)

    assert refused.value.diag.constraint_name == constraint


def test_an_order_always_has_a_ceiling_and_may_have_a_peg(db: psycopg.Connection) -> None:
    _order(db, limit_bps=None)
    _order(db, limit_price=MAX_PRICE, hold_microdollars=MAX_HOLD_MICRODOLLARS)
    _order(db, limit_bps=MAX_PERCENT_BPS)
    _order(db, quantity=MAX_ORDER_REQUESTS, open_quantity=MAX_ORDER_REQUESTS)

    with pytest.raises(errors.NotNullViolation), db.transaction():
        _order(db, limit_price=None)


def test_a_batch_has_one_order(db: psycopg.Connection) -> None:
    _order(db, batch_id="batch-twice")

    with pytest.raises(errors.UniqueViolation), db.transaction():
        _order(db, batch_id="batch-twice")


@pytest.mark.parametrize(
    ("columns", "constraint"),
    [
        ({"status": "open"}, "spare_offers_status"),
        ({"limit_bps": None}, "spare_offers_one_limit"),
        ({"limit_price": 1, "limit_bps": 1}, "spare_offers_one_limit"),
        ({"limit_bps": -5}, "spare_offers_limit_in_range"),
        ({"limit_bps": 0}, "spare_offers_limit_in_range"),
        ({"limit_bps": MAX_PERCENT_BPS + 1}, "spare_offers_limit_in_range"),
        ({"limit_bps": None, "limit_price": 0}, "spare_offers_limit_in_range"),
        ({"limit_bps": None, "limit_price": MAX_PRICE + 1}, "spare_offers_limit_in_range"),
        ({"max_concurrency": -1}, "spare_offers_capacity"),
        ({"in_flight": -1}, "spare_offers_capacity"),
    ],
)
def test_a_bad_offer_is_refused(db: psycopg.Connection, columns: dict[str, object], constraint: str) -> None:
    with pytest.raises(errors.CheckViolation) as refused, db.transaction():
        _offer(db, **columns)

    assert refused.value.diag.constraint_name == constraint


def test_an_offer_is_priced_by_a_peg_or_by_a_fixed_price_up_to_the_largest(db: psycopg.Connection) -> None:
    _offer(db, limit_bps=1)
    _offer(db, limit_bps=MAX_PERCENT_BPS)
    _offer(db, limit_bps=None, limit_price=1)
    _offer(db, limit_bps=None, limit_price=MAX_PRICE)


def test_a_provider_has_one_offer_per_model_in_a_grade(db: psycopg.Connection) -> None:
    _offer(db, provider="provider-once", model="example/model")

    with pytest.raises(errors.UniqueViolation) as refused, db.transaction():
        _offer(db, provider="provider-once", model="example/model")
    assert refused.value.diag.constraint_name == "spare_offers_one_per_model"


@pytest.mark.parametrize(
    ("columns", "constraint"),
    [
        ({"status": "running"}, "spare_grants_status"),
        ({"quantity": 0}, "spare_grants_positive"),
        ({"price": 0}, "spare_grants_positive"),
        ({"status": "claimed"}, "spare_grants_lease_only_when_claimed"),
        ({"status": "claimed", "lease_expires_at": "2030-01-01T00:00:00Z"}, "spare_grants_lease_only_when_claimed"),
        ({"status": "lapsed", "lease_expires_at": "2030-01-01T00:00:00Z"}, "spare_grants_lease_only_when_claimed"),
        ({"status": "settled", "lease_expires_at": "2030-01-01T00:00:00Z"}, "spare_grants_lease_only_when_claimed"),
        ({"lease_expires_at": "2030-01-01T00:00:00Z"}, "spare_grants_lease_only_when_claimed"),
        ({"claimed_by": "gateway-1"}, "spare_grants_lease_only_when_claimed"),
        ({"status": "settled", "delivered_quantity": 6}, "spare_grants_delivery"),
        ({"status": "settled", "delivered_quantity": -1}, "spare_grants_delivery"),
        ({"status": "settled", "delivered_quantity": 1, "weighted_tokens": -1}, "spare_grants_delivery"),
        ({"delivered_quantity": 1}, "spare_grants_results_only_when_settled"),
        ({"charged_microdollars": 1}, "spare_grants_results_only_when_settled"),
        ({"status": "settled", "charged_microdollars": 1}, "spare_grants_settled_charge_needs_delivery"),
        ({"status": "settled", "weighted_tokens": 1}, "spare_grants_settled_charge_needs_delivery"),
        (
            {"status": "settled", "delivered_quantity": 1, "charged_microdollars": 1},
            "spare_grants_settled_charge_tokens_at_price",
        ),
        (
            {"status": "settled", "delivered_quantity": 1, "weighted_tokens": 1_380_000_000, "charged_microdollars": 19_841},
            "spare_grants_settled_charge_tokens_at_price",
        ),
        (
            {"status": "settled", "delivered_quantity": 1, "weighted_tokens": MAX_WEIGHTED_TOKENS + 1},
            "spare_grants_delivery",
        ),
    ],
)
def test_a_bad_grant_is_refused(db: psycopg.Connection, columns: dict[str, object], constraint: str) -> None:
    with pytest.raises(errors.CheckViolation) as refused, db.transaction():
        _grant(db, **columns)

    assert refused.value.diag.constraint_name == constraint


@pytest.mark.parametrize(
    ("elsewhere", "constraint"),
    [
        ("round", "spare_grants_at_the_rounds_price"),
        ("order", "spare_grants_for_the_buyers_order"),
        ("offer", "spare_grants_from_the_sellers_offer"),
    ],
)
def test_a_grant_stays_inside_one_grade(db: psycopg.Connection, elsewhere: str, constraint: str) -> None:
    """The round, the order and the offer of a grant are all in its grade."""
    db.execute("INSERT INTO spare_grades (grade) VALUES ('A') ON CONFLICT DO NOTHING")

    def grade(part: str) -> str:
        return "A" if part == elsewhere else "B"

    with pytest.raises(errors.ForeignKeyViolation) as refused, db.transaction():
        _grant(
            db,
            clear_id=_round(db, grade=grade("round")),
            order_id=_order(db, grade=grade("order")),
            offer_id=_offer(db, grade=grade("offer")),
        )

    assert refused.value.diag.constraint_name == constraint


def test_a_grant_never_joins_one_accounts_order_and_offer(db: psycopg.Connection) -> None:
    order_id, offer_id = _order(db, owner="ws-both"), _offer(db, owner="ws-both")

    with pytest.raises(errors.CheckViolation) as refused, db.transaction():
        _grant(db, order_id=order_id, buyer="ws-both", offer_id=offer_id, seller="ws-both")

    assert refused.value.diag.constraint_name == "spare_grants_two_parties"


@pytest.mark.parametrize(
    ("party", "constraint"),
    [("buyer", "spare_grants_for_the_buyers_order"), ("seller", "spare_grants_from_the_sellers_offer")],
)
def test_a_grant_names_the_accounts_that_own_its_order_and_offer(
    db: psycopg.Connection, party: str, constraint: str
) -> None:
    with pytest.raises(errors.ForeignKeyViolation) as refused, db.transaction():
        _grant(db, **{party: "ws-someone-else"})

    assert refused.value.diag.constraint_name == constraint


def test_a_grant_can_lapse_before_or_after_it_is_claimed(db: psycopg.Connection) -> None:
    unclaimed, claimed = _grant(db), _grant(db)
    db.execute(
        "UPDATE spare_grants SET status = 'claimed', claimed_by = 'gateway-1', "
        "lease_expires_at = now() WHERE grant_id = %s",
        [claimed],
    )

    db.execute(
        "UPDATE spare_grants SET status = 'lapsed', lease_expires_at = NULL WHERE grant_id = ANY(%s)",
        [[unclaimed, claimed]],
    )

    rows = db.execute(
        "SELECT status, claimed_by FROM spare_grants WHERE grant_id = ANY(%s) ORDER BY claimed_by NULLS FIRST",
        [[unclaimed, claimed]],
    ).fetchall()
    assert rows == [("lapsed", None), ("lapsed", "gateway-1")]


def test_a_grant_trades_at_its_rounds_price(db: psycopg.Connection) -> None:
    clear_id = _round(db, 30)

    _grant(db, clear_id=clear_id, price=30)

    with pytest.raises(errors.ForeignKeyViolation) as refused, db.transaction():
        _grant(db, clear_id=clear_id, price=31)
    assert refused.value.diag.constraint_name == "spare_grants_at_the_rounds_price"


def test_a_grant_can_be_claimed_under_a_lease_and_settled(db: psycopg.Connection) -> None:
    grant_id = _grant(db)

    db.execute(
        "UPDATE spare_grants SET status = 'claimed', claimed_by = 'gateway-1', "
        "lease_expires_at = now() + interval '2 minutes' WHERE grant_id = %s",
        [grant_id],
    )
    usage = {"input_tokens": 120_000_000, "output_tokens": 4_500_000}
    db.execute(
        "UPDATE spare_grants SET status = 'settled', lease_expires_at = NULL, delivered_quantity = 4, "
        "weighted_tokens = %s, charged_microdollars = %s WHERE grant_id = %s",
        [weighted_tokens(**usage), usage_cost_microdollars(14_378_378, **usage), grant_id],
    )

    row = db.execute(
        "SELECT status, delivered_quantity, weighted_tokens, charged_microdollars FROM spare_grants "
        "WHERE grant_id = %s",
        [grant_id],
    ).fetchone()
    assert row == ("settled", 4, 1_380_000_000, 19_842_162)


@pytest.mark.parametrize(
    ("price", "usage"),
    [
        (50_000_000, {"input_tokens": 1, "output_tokens": 0}),  # exactly half a microdollar
        (250_000_000, {"input_tokens": 1, "output_tokens": 0}),  # 2.5: half up, not half to even
        (49_999_999, {"input_tokens": 1, "output_tokens": 0}),  # rounds to nothing
        (14_378_378, {"input_tokens": 120_000_000, "output_tokens": 4_500_000}),
        (1, {"input_tokens": 0, "output_tokens": 0, "cached_tokens": 1}),
        # The largest price and usage the columns hold comfortably: the product passes bigint.
        (2_000_000_000, {"input_tokens": 50_000_000_000, "output_tokens": 50_000_000_000}),
        # 1,500,000,000.999999999 microdollars before the half is added and dropped
        # again: a division that rounds its result reports one more.
        (1_000_000_001, {"input_tokens": 0, "output_tokens": 0, "cached_tokens": 1_499_999_999}),
        # The largest price and the most one grant can carry: 10**18 microdollars.
        (MAX_PRICE, {"input_tokens": 0, "output_tokens": 0, "cached_tokens": MAX_WEIGHTED_TOKENS}),
    ],
)
def test_a_settled_grant_is_charged_exactly_what_the_pricing_function_says(
    db: psycopg.Connection, price: int, usage: dict[str, int]
) -> None:
    """The table repeats pricing.usage_cost_microdollars: it stores that amount
    and refuses a microdollar either side of it."""
    units, charge = weighted_tokens(**usage), usage_cost_microdollars(price, **usage)
    settled = {"status": "settled", "delivered_quantity": 1, "price": price, "weighted_tokens": units}

    _grant(db, **settled, charged_microdollars=charge)

    for wrong in (charge - 1, charge + 1):
        if wrong < 0:
            continue
        with pytest.raises(errors.CheckViolation) as refused, db.transaction():
            _grant(db, **settled, charged_microdollars=wrong)
        assert refused.value.diag.constraint_name == "spare_grants_settled_charge_tokens_at_price"


@pytest.mark.parametrize(
    ("price", "volume", "demand", "supply"),
    [
        (None, 3, 3, 3),
        (None, 0, 1, 0),
        (None, 0, 0, 1),
        (14_378_378, 0, 0, 0),
        (0, 3, 3, 3),
        (14_378_378, 3, 2, 3),
        (14_378_378, 3, 3, 2),
        (14_378_378, 1, 2, 2),
        (14_378_378, 3, -1, -1),
        (14_378_378, 3, 0, 0),
    ],
)
def test_a_round_is_recorded_only_as_the_auction_can_report_it(
    db: psycopg.Connection, price: int | None, volume: int, demand: int, supply: int
) -> None:
    """A price exactly when something traded, and a volume that is all the
    demand or all the supply at that price, whichever is smaller."""
    with pytest.raises(errors.CheckViolation) as refused, db.transaction():
        db.execute(
            "INSERT INTO spare_clears (grade, cleared_at, index_level, price, volume, demand_at_price, "
            "supply_at_price) VALUES ('B', clock_timestamp(), 133000000, %s, %s, %s, %s)",
            [price, volume, demand, supply],
        )

    assert refused.value.diag.constraint_name == "spare_clears_price_with_volume"


def test_a_rounds_totals_can_pass_what_one_order_or_offer_may_hold(db: psycopg.Connection) -> None:
    """Three thousand orders of a million requests each are three billion
    requests of demand, more than a 32-bit column holds. The same goes for
    supply, volume and the operator's share."""
    stored = db.execute(
        "INSERT INTO spare_clears (grade, cleared_at, index_level, price, volume, house_volume, "
        "demand_at_price, supply_at_price) VALUES ('B', clock_timestamp(), 133000000, 30, 3000000000, "
        "3000000000, 3000000001, 3000000000) RETURNING volume, house_volume, demand_at_price, supply_at_price"
    ).fetchone()

    assert stored == (3_000_000_000, 3_000_000_000, 3_000_000_001, 3_000_000_000)


def test_a_rounds_price_stays_inside_the_bound(db: psycopg.Connection) -> None:
    insert = (
        "INSERT INTO spare_clears (grade, cleared_at, price, volume, demand_at_price, supply_at_price) "
        "VALUES ('B', clock_timestamp(), %s, 1, 1, 1)"
    )

    db.execute(insert, [MAX_PRICE])

    with pytest.raises(errors.CheckViolation) as refused, db.transaction():
        db.execute(insert, [MAX_PRICE + 1])
    assert refused.value.diag.constraint_name == "spare_clears_price_in_range"


@pytest.mark.parametrize("index_level", [None, 1, MAX_INDEX_LEVEL])
def test_a_round_records_the_index_level_it_used_or_none(db: psycopg.Connection, index_level: int | None) -> None:
    """None for a round of fixed limits while the index was unpublished."""
    db.execute(
        "INSERT INTO spare_clears (grade, cleared_at, index_level, price, volume, demand_at_price, "
        "supply_at_price) VALUES ('B', clock_timestamp(), %s, 30, 3, 3, 64)",
        [index_level],
    )


@pytest.mark.parametrize("index_level", [0, -1, MAX_INDEX_LEVEL + 1])
def test_a_rounds_index_level_stays_inside_the_bound(db: psycopg.Connection, index_level: int) -> None:
    with pytest.raises(errors.CheckViolation) as refused, db.transaction():
        db.execute(
            "INSERT INTO spare_clears (grade, cleared_at, index_level, price, volume, demand_at_price, "
            "supply_at_price) VALUES ('B', clock_timestamp(), %s, 30, 3, 3, 64)",
            [index_level],
        )
    assert refused.value.diag.constraint_name == "spare_clears_index_in_range"


def test_the_operators_share_of_a_round_cannot_exceed_the_round(db: psycopg.Connection) -> None:
    with pytest.raises(errors.CheckViolation) as refused, db.transaction():
        db.execute(
            "INSERT INTO spare_clears (grade, cleared_at, index_level, price, volume, house_volume, "
            "demand_at_price, supply_at_price) VALUES ('B', clock_timestamp(), 133000000, 14378378, 3, 4, 3, 3)"
        )

    assert refused.value.diag.constraint_name == "spare_clears_house_within_volume"


def test_a_grade_clears_once_per_round(db: psycopg.Connection) -> None:
    insert = (
        "INSERT INTO spare_clears (grade, cleared_at, index_level) "
        "VALUES ('B', '2030-01-01T00:00:00Z', 133000000)"
    )
    db.execute(insert)

    with pytest.raises(errors.UniqueViolation), db.transaction():
        db.execute(insert)


CHARGE = (
    "INSERT INTO spare_ledger_outbox (kind, order_id, grant_id, amount_microdollars, "
    "provider_microdollars, fee_microdollars, idempotency_key) VALUES ('charge', %s, %s, %s, %s, %s, %s)"
)


def _order_of(db: psycopg.Connection, grant_id: str) -> str:
    order_id = db.execute("SELECT order_id FROM spare_grants WHERE grant_id = %s", [grant_id]).fetchone()
    assert order_id is not None
    return str(order_id[0])


def _settled_grant(db: psycopg.Connection, charge: int) -> tuple[str, str]:
    """A settled grant that cost exactly ``charge``, and its order. At a price
    of one microdollar per weighted token the charge is the token count."""
    grant_id = _grant(
        db,
        status="settled",
        delivered_quantity=1,
        price=TOKENS_PER_BILLION,
        weighted_tokens=charge,
        charged_microdollars=charge,
    )
    return grant_id, _order_of(db, grant_id)


@pytest.mark.parametrize("fee_bps", [0, 1, 500, 3333, 10_000])
@pytest.mark.parametrize("cost", [1, 19, 19_861_716, 9_999_999_999])
def test_the_outbox_takes_the_split_the_code_computes_and_no_other(
    db: psycopg.Connection, cost: int, fee_bps: int
) -> None:
    provider, fee = split_fee(cost, fee_bps)
    grant_id, order_id = _settled_grant(db, cost)
    too_much = (provider + 1, fee)
    too_little = (provider - 1, fee) if provider else (provider, fee - 1)

    for wrong in (too_much, too_little):
        with pytest.raises(errors.CheckViolation) as refused, db.transaction():
            db.execute(CHARGE, [order_id, grant_id, cost, *wrong, f"charge:{grant_id}:skewed"])
        assert refused.value.diag.constraint_name == "spare_ledger_outbox_charge_splits_exactly"

    db.execute(CHARGE, [order_id, grant_id, cost, provider, fee, f"charge:{grant_id}"])


def test_a_grant_is_charged_once_whatever_key_the_second_attempt_carries(db: psycopg.Connection) -> None:
    grant_id, order_id = _settled_grant(db, 19)
    db.execute(CHARGE, [order_id, grant_id, 19, 19, 0, f"charge:{grant_id}"])

    with pytest.raises(errors.UniqueViolation) as refused, db.transaction():
        db.execute(CHARGE, [order_id, grant_id, 19, 19, 0, f"charge:{grant_id}:again"])
    assert refused.value.diag.constraint_name == "spare_ledger_outbox_one_charge_per_grant"

    other, other_order = _settled_grant(db, 19)
    with pytest.raises(errors.UniqueViolation) as refused, db.transaction():
        db.execute(CHARGE, [other_order, other, 19, 19, 0, f"charge:{grant_id}"])
    assert refused.value.diag.constraint_name == "spare_ledger_outbox_once"


def test_a_charge_is_for_its_grants_order_and_exactly_what_the_grant_recorded(db: psycopg.Connection) -> None:
    grant_id, order_id = _settled_grant(db, 19)

    for amount, order in ((18, order_id), (20, order_id), (19, _order(db))):
        with pytest.raises(errors.ForeignKeyViolation) as refused, db.transaction():
            db.execute(CHARGE, [order, grant_id, amount, amount, 0, uuid.uuid4().hex])
        assert refused.value.diag.constraint_name == "spare_ledger_outbox_charges_what_the_grant_recorded"


def test_a_grant_that_has_not_settled_cannot_be_charged(db: psycopg.Connection) -> None:
    grant_id = _grant(db)
    order_id = _order_of(db, grant_id)

    with pytest.raises(errors.ForeignKeyViolation) as unsettled, db.transaction():
        db.execute(CHARGE, [order_id, grant_id, 999, 999, 0, uuid.uuid4().hex])
    assert unsettled.value.diag.constraint_name == "spare_ledger_outbox_charges_what_the_grant_recorded"

    with pytest.raises(errors.CheckViolation) as nothing, db.transaction():
        db.execute(CHARGE, [order_id, grant_id, 0, 0, 0, uuid.uuid4().hex])
    assert nothing.value.diag.constraint_name == "spare_ledger_outbox_charge_moves_money"


@pytest.mark.parametrize("final", ["settled", "lapsed"])
@pytest.mark.parametrize(
    "change",
    [
        "UPDATE spare_grants SET updated_at = now() WHERE grant_id = %s",
        "UPDATE spare_grants SET status = 'offered' WHERE grant_id = %s",
        "UPDATE spare_grants SET quantity = quantity + 1 WHERE grant_id = %s",
        "DELETE FROM spare_grants WHERE grant_id = %s",
    ],
)
def test_a_settled_or_lapsed_grant_never_changes(db: psycopg.Connection, final: str, change: str) -> None:
    grant_id = _grant(db, status=final)

    with pytest.raises(errors.RestrictViolation, match="cannot be changed"), db.transaction():
        db.execute(change, [grant_id])  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "change",
    [
        # Each keeps the charge the same and so would pass every other constraint.
        "UPDATE spare_grants SET delivered_quantity = 2 WHERE grant_id = %s",
        "UPDATE spare_grants SET weighted_tokens = 21 WHERE grant_id = %s",
        "UPDATE spare_grants SET claimed_by = 'someone-else' WHERE grant_id = %s",
    ],
)
def test_a_charged_grant_cannot_be_rewritten_around_its_charge(db: psycopg.Connection, change: str) -> None:
    """20 weighted tokens at 100,000,000 cost 2 microdollars, and so do 21."""
    grant_id = _grant(
        db, status="settled", delivered_quantity=1, price=100_000_000, weighted_tokens=20, charged_microdollars=2
    )
    db.execute(CHARGE, [_order_of(db, grant_id), grant_id, 2, 2, 0, uuid.uuid4().hex])

    with pytest.raises(errors.RestrictViolation, match="cannot be changed"), db.transaction():
        db.execute(change, [grant_id])  # type: ignore[arg-type]


def _charged(db: psycopg.Connection) -> int:
    grant_id, order_id = _settled_grant(db, 19)
    outbox_id = db.execute(CHARGE + " RETURNING outbox_id", [order_id, grant_id, 19, 19, 0, uuid.uuid4().hex]).fetchone()
    assert outbox_id is not None
    return int(outbox_id[0])


def test_a_ledger_instruction_is_marked_applied_once(db: psycopg.Connection) -> None:
    outbox_id = _charged(db)

    db.execute("UPDATE spare_ledger_outbox SET applied_at = now() WHERE outbox_id = %s", [outbox_id])

    for again in ("now()", "NULL"):
        with pytest.raises(errors.RestrictViolation, match="only be marked applied"), db.transaction():
            db.execute(
                f"UPDATE spare_ledger_outbox SET applied_at = {again} WHERE outbox_id = %s",  # noqa: S608
                [outbox_id],
            )


@pytest.mark.parametrize(
    "change",
    [
        "UPDATE spare_ledger_outbox SET idempotency_key = 'another' WHERE outbox_id = %s",
        "UPDATE spare_ledger_outbox SET provider_microdollars = 18, fee_microdollars = 1 WHERE outbox_id = %s",
        "UPDATE spare_ledger_outbox SET applied_at = now(), idempotency_key = 'another' WHERE outbox_id = %s",
        "UPDATE spare_ledger_outbox SET created_at = now() - interval '1 day' WHERE outbox_id = %s",
        "UPDATE spare_ledger_outbox SET applied_at = applied_at WHERE outbox_id = %s",
        "DELETE FROM spare_ledger_outbox WHERE outbox_id = %s",
    ],
)
def test_a_ledger_instruction_cannot_be_rewritten_or_removed(db: psycopg.Connection, change: str) -> None:
    """So a grant cannot be charged again by deleting its charge, or requeued
    under another key."""
    outbox_id = _charged(db)

    with pytest.raises(errors.RestrictViolation, match="only be marked applied"), db.transaction():
        db.execute(change, [outbox_id])  # type: ignore[arg-type]


# Every column of a ledger instruction except applied_at, with a change to try
# on it. outbox_id is an identity column, which PostgreSQL never lets a
# statement set.
OUTBOX_CHANGES = {
    "kind": "'release'",
    "order_id": "order_id || 'x'",
    "grant_id": "NULL",
    "amount_microdollars": "amount_microdollars + 1",
    "provider_microdollars": "provider_microdollars + 1",
    "fee_microdollars": "fee_microdollars + 1",
    "idempotency_key": "idempotency_key || 'x'",
    "created_at": "created_at - interval '1 day'",
}


def test_every_column_of_a_ledger_instruction_is_covered(db: psycopg.Connection) -> None:
    """A column added later has to be added to the list above, so the next
    test tries it."""
    columns = {
        str(row[0])
        for row in db.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND table_name = 'spare_ledger_outbox'"
        )
    }

    assert columns == set(OUTBOX_CHANGES) | {"outbox_id", "applied_at"}
    with pytest.raises(errors.GeneratedAlways), db.transaction():
        db.execute("UPDATE spare_ledger_outbox SET outbox_id = outbox_id + 1000000")


@pytest.mark.parametrize("column", sorted(OUTBOX_CHANGES))
def test_marking_a_ledger_instruction_applied_changes_nothing_else(db: psycopg.Connection, column: str) -> None:
    outbox_id = _charged(db)
    change = f"{column} = {OUTBOX_CHANGES[column]}"

    for assignments in (f"applied_at = now(), {change}", change):
        with pytest.raises(errors.RestrictViolation, match="only be marked applied"), db.transaction():
            db.execute(
                f"UPDATE spare_ledger_outbox SET {assignments} WHERE outbox_id = %s",  # noqa: S608
                [outbox_id],
            )


def test_the_ledger_instructions_cannot_be_emptied(db: psycopg.Connection) -> None:
    _charged(db)

    with pytest.raises(errors.RestrictViolation, match="only be marked applied"), db.transaction():
        db.execute("TRUNCATE spare_ledger_outbox")
    with pytest.raises(errors.RestrictViolation, match="only be marked applied"), db.transaction():
        db.execute("TRUNCATE spare_grants CASCADE")


def test_an_order_has_one_hold_and_one_release(db: psycopg.Connection) -> None:
    order_id = _order(db)
    instruction = (
        "INSERT INTO spare_ledger_outbox (kind, order_id, amount_microdollars, idempotency_key) "
        "VALUES (%s, %s, 1000000, %s)"
    )
    db.execute(instruction, ["hold", order_id, f"hold:{order_id}"])
    db.execute(instruction, ["release", order_id, f"release:{order_id}"])

    for kind in ("hold", "release"):
        with pytest.raises(errors.UniqueViolation) as refused, db.transaction():
            db.execute(instruction, [kind, order_id, uuid.uuid4().hex])
        assert refused.value.diag.constraint_name == "spare_ledger_outbox_one_hold_one_release"


@pytest.mark.parametrize(
    ("kind", "with_grant", "provider", "constraint"),
    [
        ("refund", False, 0, "spare_ledger_outbox_kind"),
        ("charge", False, 0, "spare_ledger_outbox_charge_names_grant"),
        ("hold", True, 0, "spare_ledger_outbox_charge_names_grant"),
        ("hold", False, 5, "spare_ledger_outbox_charge_splits_exactly"),
    ],
)
def test_a_bad_ledger_instruction_is_refused(
    db: psycopg.Connection, kind: str, with_grant: bool, provider: int, constraint: str
) -> None:
    grant_id = _grant(db)

    with pytest.raises(errors.CheckViolation) as refused, db.transaction():
        db.execute(
            "INSERT INTO spare_ledger_outbox (kind, order_id, grant_id, amount_microdollars, "
            "provider_microdollars, idempotency_key) VALUES (%s, %s, %s, 5, %s, %s)",
            [kind, _order_of(db, grant_id), grant_id if with_grant else None, provider, uuid.uuid4().hex],
        )

    assert refused.value.diag.constraint_name == constraint


def test_a_halt_reason_needs_a_halt(db: psycopg.Connection) -> None:
    with pytest.raises(errors.CheckViolation), db.transaction():
        db.execute("INSERT INTO spare_grades (grade, halted_reason) VALUES ('C', 'provider outage')")

    db.execute("INSERT INTO spare_grades (grade, halted, halted_reason) VALUES ('C', true, 'provider outage')")


@pytest.mark.parametrize(
    "change",
    [
        "UPDATE spare_events SET kind = 'rewritten'",
        "DELETE FROM spare_events",
        "TRUNCATE spare_events",
    ],
)
def test_the_audit_trail_cannot_be_changed(db: psycopg.Connection, change: str) -> None:
    db.execute("INSERT INTO spare_events (kind, grade, detail) VALUES ('order_accepted', 'B', '{\"n\": 1}')")
    before = db.execute("SELECT count(*) FROM spare_events").fetchone()

    with pytest.raises(errors.RestrictViolation, match="append-only"), db.transaction():
        db.execute(change)  # type: ignore[arg-type]

    assert db.execute("SELECT count(*) FROM spare_events").fetchone() == before
