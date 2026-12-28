from __future__ import annotations

import pytest
from hypothesis import given
from hypothesis import strategies as st

from trusted_router import money
from trusted_router.money import (
    REMEMBERED_REFUSAL_KINDS,
    dollars_to_cents,
    dollars_to_microdollars,
    microdollars_per_million_tokens_to_token_decimal,
    microdollars_to_decimal,
    require_remembered_refusal_id,
    token_cost_microdollars,
)
from trusted_router.storage import STORE
from trusted_router.stripe_trust_history import credit_evidence_ids


def test_microdollars_format_without_float_rounding() -> None:
    assert microdollars_to_decimal(1) == "0.000001"
    assert microdollars_to_decimal(10_000) == "0.01"
    assert microdollars_to_decimal(1_000_000) == "1"
    assert microdollars_to_decimal(1_234_567) == "1.234567"


def test_decimal_inputs_convert_to_integer_microdollars_and_cents() -> None:
    assert dollars_to_microdollars("0.000001") == 1
    assert dollars_to_microdollars("25.123456") == 25_123_456
    assert dollars_to_cents("25.125") == 2513


def test_storage_key_update_uses_decimal_microdollar_parsing() -> None:
    user = STORE.ensure_user("money-limit@example.com")
    workspace = STORE.list_workspaces_for_user(user.id)[0]
    _, key = STORE.create_api_key(
        workspace_id=workspace.id,
        name="precise",
        creator_user_id=user.id,
    )

    updated = STORE.update_key(key.hash, {"limit": "0.000001"})

    assert updated is not None
    assert updated.limit_microdollars == 1


def test_per_million_token_prices_support_one_cent_discounts() -> None:
    assert microdollars_per_million_tokens_to_token_decimal(4_990_000) == "0.00000499"
    assert token_cost_microdollars(1_000_000, 4_990_000) == 4_990_000
    assert token_cost_microdollars(20, 4_990_000) == 100


@given(st.integers(min_value=-10_000_000_000, max_value=10_000_000_000))
def test_microdollar_decimal_representation_round_trips_without_float(value: int) -> None:
    assert dollars_to_microdollars(microdollars_to_decimal(value)) == value


@given(
    st.integers(min_value=0, max_value=10_000_000),
    st.integers(min_value=0, max_value=50_000_000),
)
def test_token_cost_is_monotonic_and_integer(tokens: int, price: int) -> None:
    cost = token_cost_microdollars(tokens, price)
    assert isinstance(cost, int)
    assert cost >= 0
    assert token_cost_microdollars(tokens + 1, price) >= cost


def test_only_auction_holds_may_remember_a_refusal() -> None:
    """The list of kinds that may remember a refusal, written down.

    A kind belongs here only if no payment, grant or transfer forms an id that
    starts with it and a colon: a refusal remembered under such an id would
    turn that operation away as a replay. Change this test with the list.
    """
    assert frozenset({"auction_hold"}) == REMEMBERED_REFUSAL_KINDS
    # Frozen: no caller can add a kind to it at run time.
    assert isinstance(REMEMBERED_REFUSAL_KINDS, frozenset)


def test_remembered_refusal_id_is_the_kind_a_colon_and_something() -> None:
    # Neither call raises: one character after the colon is enough.
    require_remembered_refusal_id("auction_hold:x", "auction_hold")
    require_remembered_refusal_id("auction_hold:order-1:leg-2", "auction_hold")
    for event_id in (
        "",
        "auction_hold",
        "auction_hold:",
        "auction_holdx:1",
        "x-auction_hold:1",
        " auction_hold:1",
        "AUCTION_HOLD:1",
        ":1",
        "other:1",
    ):
        with pytest.raises(ValueError, match="^event_id_must_start_with_kind$"):
            require_remembered_refusal_id(event_id, "auction_hold")


@pytest.mark.parametrize(
    "kind",
    ["", "stripe_checkout", "verification_fee", "AUCTION_HOLD", "auction_hold ", "auction_hold:", "auction_hol"],
)
def test_a_kind_that_is_not_listed_is_refused_before_the_id_is_judged(kind: str) -> None:
    for event_id in (f"{kind}:1", "auction_hold:1", "", kind):
        with pytest.raises(ValueError, match="^kind_cannot_remember_refusal$"):
            require_remembered_refusal_id(event_id, kind)


def test_remembered_refusal_id_must_carry_the_kind_of_its_own_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With two listed kinds, the prefix of the other listed kind does not do."""
    monkeypatch.setattr(
        money, "REMEMBERED_REFUSAL_KINDS", frozenset({"auction_hold", "second_kind"})
    )
    require_remembered_refusal_id("second_kind:1", "second_kind")
    require_remembered_refusal_id("auction_hold:1", "auction_hold")
    with pytest.raises(ValueError, match="^event_id_must_start_with_kind$"):
        require_remembered_refusal_id("second_kind:1", "auction_hold")
    with pytest.raises(ValueError, match="^event_id_must_start_with_kind$"):
        require_remembered_refusal_id("auction_hold:1", "second_kind")


def test_no_listed_kind_can_remember_a_refusal_under_a_payment_evidence_id() -> None:
    """Reconciliation reads a marker under any of these ids as "credited"."""
    ach = {"id": "pi_ach", "metadata": {"payment_method": "ach"}}
    x402 = {"id": "pi_x402", "metadata": {"payment_method": "x402"}}
    card = {"id": "pi_card", "metadata": {}}
    evidence_ids = [
        *credit_evidence_ids(ach, checkout_session={"id": "cs_ach"}),
        *credit_evidence_ids(x402),
        *credit_evidence_ids(card, crediting_event_ids=("evt_card",)),
        "paypal_capture:CAPTURE",
        "adyen_checkout:REFERENCE",
        "lifetime_backfill:paypal:CAPTURE",
        # The id of a payment fact a history scan wrote: a credit for the same
        # payment reads a marker under it as "already credited".
        "trust-backfill:stripe:payment:pi_card",
    ]
    # The builders ran: each family of ids is there.
    for family in (
        "stripe_checkout:pi_ach",
        "stripe_checkout:cs_ach",
        "x402:pi_x402",
        "lifetime_backfill:stripe:pi_card",
        "evt_card",
    ):
        assert family in evidence_ids

    for evidence_id in evidence_ids:
        for kind in sorted(REMEMBERED_REFUSAL_KINDS):
            with pytest.raises(ValueError, match="^event_id_must_start_with_kind$"):
                require_remembered_refusal_id(evidence_id, kind)
        # The kind that would fit the id is not a listed kind.
        fitting_kind = evidence_id.split(":", 1)[0]
        with pytest.raises(ValueError, match="^kind_cannot_remember_refusal$"):
            require_remembered_refusal_id(evidence_id, fitting_kind)
