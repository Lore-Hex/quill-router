from __future__ import annotations

import hashlib
import json
import logging
import re
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import HTTPException
from starlette.requests import Request

from tests.fakes.spanner import (
    FakeSpannerDatabase,
    _evaluate_authorization_json,
    _FakeSnapshot,
    _FakeTransaction,
    _ParamTypes,
    _validate_json_arguments,
    make_fake_store,
)
from tests.fixtures.stage_d.storage_codec_5832dd29 import json_body as parent_json_body
from trusted_router import storage_gcp_authorize as authorize_mod
from trusted_router import storage_gcp_counter_dml as counter_dml
from trusted_router import storage_gcp_request_records as request_records
from trusted_router.app_markup_billing import (
    app_markup_microdollars,
    app_markup_microdollars_from_charge,
    app_markup_owner_share_microdollars,
    app_markup_payout_event_id,
)
from trusted_router.catalog_data import Model, ModelEndpoint
from trusted_router.config import Settings
from trusted_router.gateway_boot import GatewayBoot, boot_auth_digest
from trusted_router.pricing import signed_receipt_price_microdollars
from trusted_router.receipt_keys import b64url_encode
from trusted_router.routes.internal import gateway
from trusted_router.schemas import GatewayHeartbeatRequest
from trusted_router.services import settle_outbox_drain
from trusted_router.services.shape_counts import Compared
from trusted_router.stage_d import (
    MESSAGES_SNAPSHOT_REASON,
    NOT_STREAMING_SNAPSHOT_REASON,
    endpoint_cost_microdollars_from_document,
)
from trusted_router.storage import configure_store
from trusted_router.storage_gcp import SpannerStore
from trusted_router.storage_gcp_authorize import (
    SettleOutcome,
    reap_expired_reservations_result,
    typed_finalize_atomic,
)
from trusted_router.storage_gcp_codec import json_body
from trusted_router.storage_gcp_counter_dml import insert_reservation
from trusted_router.storage_gcp_counters import CREDIT_BALANCE_TABLE, KEY_LIMIT_TABLE
from trusted_router.storage_gcp_request_records import (
    insert_gateway_authorization,
    mark_gateway_authorization_settled,
    read_gateway_authorization,
)
from trusted_router.storage_gcp_stage_d import (
    HeartbeatResult,
    evaluate_heartbeat_pure,
    heartbeat_gateway_atomic,
)
from trusted_router.storage_models import GatewayAuthorization, Generation
from trusted_router.types import UsageType

FIXTURES = Path(__file__).parent / "fixtures" / "stage_d"
NOW = datetime(2026, 9, 2, tzinfo=UTC)
MONITOR_TAGS = {"purpose": "synthetic_monitoring"}


def _literal(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


def _json(name: str) -> Any:
    return json.loads(_literal(name))


def _usage(*, input_tokens: int = 100, output_tokens: int = 10) -> dict[str, int]:
    return {
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cache_read_input_tokens": 0,
        "cache_creation_input_tokens": 0,
        "price_tier_input_tokens": 0,
        "reasoning_tokens": 0,
    }


def _seed(
    *,
    settled: bool = False,
    cohort: bool = True,
    heartbeat_seq: int = 0,
    heartbeat_hash: str | None = None,
    delivered_usage: dict[str, int] | None = None,
    app_markup_basis_points: int = 0,
    receipt_fee_basis_points: int = 0,
    stage_d_boot_kid: str | None = None,
    database: FakeSpannerDatabase | None = None,
    estimated_microdollars: int = 300,
    credit_reserved_micro: int = 300,
    stage_d_max_output_tokens: int = 100,
    stage_d_prompt_tokens: int = 100,
    pricing_snapshot: str | None = None,
    tags: dict[str, str] | None = None,
    suffix: str = "",
) -> tuple[FakeSpannerDatabase, GatewayAuthorization]:
    authorization = GatewayAuthorization(
        id=f"gwa-stage-d-fixture{suffix}",
        tags=dict(tags or {}),
        workspace_id="workspace",
        key_hash="key",
        model_id="model",
        provider="anthropic",
        usage_type=UsageType.CREDITS,
        estimated_microdollars=estimated_microdollars,
        credit_reservation_id=f"reservation{suffix}",
        settled=settled,
        pricing_snapshot=(
            (pricing_snapshot or _literal("pricing_document.json").decode().strip())
            if cohort
            else None
        ),
        heartbeat_seq=heartbeat_seq if cohort else None,
        heartbeat_hash=heartbeat_hash,
        selected_endpoint_id="anthropic/test" if heartbeat_seq else None,
        delivered_usage=(
            json.dumps(delivered_usage, sort_keys=True, separators=(",", ":"))
            if delivered_usage is not None
            else None
        ),
        stage_d_reason="ok" if cohort else "not_streaming",
        stage_d_prompt_tokens=stage_d_prompt_tokens,
        stage_d_max_output_tokens=stage_d_max_output_tokens,
        stage_d_boot_kid=stage_d_boot_kid,
        app_id="app-stage-d" if app_markup_basis_points else "",
        app_markup_basis_points=app_markup_basis_points,
        app_owner_user_id="owner-stage-d" if app_markup_basis_points else "",
        receipt_fee_basis_points=receipt_fee_basis_points,
    )
    db = database or FakeSpannerDatabase(now=NOW)

    def seed(transaction: Any) -> None:
        insert_reservation(
            transaction,
            _ParamTypes,
            reservation_id=f"reservation{suffix}",
            workspace_id="workspace",
            key_hash="key",
            ws_shard=0,
            credit_shard=0,
            key_shard=0,
            credit_reserved_micro=credit_reserved_micro,
            key_reserved_micro=credit_reserved_micro,
            hold_usage_type="Credits",
            authorization_id=authorization.id,
            idempotency_scope=None,
            idempotency_fingerprint=None,
            expires_at=NOW + timedelta(seconds=30),
        )
        insert_gateway_authorization(
            transaction,
            _ParamTypes,
            authorization,
            created_at=NOW,
        )

    db.run_in_transaction(seed)
    if settled:
        db.reservations[f"reservation{suffix}"]["settled"] = True
    return db, authorization


def _heartbeat(
    db: FakeSpannerDatabase,
    *,
    seq: int = 1,
    endpoint_id: str = "anthropic/test",
    usage: dict[str, int] | None = None,
    payload_hash: str = "a" * 64,
    started_at: datetime = NOW,
) -> HeartbeatResult:
    return heartbeat_gateway_atomic(
        db,
        _ParamTypes,
        authorization_id="gwa-stage-d-fixture",
        seq=seq,
        started_at=started_at,
        selected_endpoint_id=endpoint_id,
        usage=usage or _usage(),
        heartbeat_hash=payload_hash,
        stream=True,
        grace_seconds=300,
        now=NOW,
    )


def test_literal_stage_d_fixtures_parse_without_model_rebuilding() -> None:
    names = [
        "pricing_document.json",
        "heartbeat_request.json",
        "heartbeat_request_duplicate.json",
        "heartbeat_response_accepted.json",
        "heartbeat_response_duplicate.json",
        "authorize_response_eligible.json",
        "authorize_response_ineligible.json",
        "settle_response_finalized.json",
        "settle_response_intent_durable.json",
        "settle_response_already_finalized.json",
        "settle_response_reaped_snapshot.json",
        "refund_response_finalized.json",
        "refund_response_intent_durable.json",
        "refund_response_already_finalized.json",
        "refund_response_reaped_snapshot.json",
        "disposition_lookup_response.json",
        "late_settle_after_reaped_snapshot_response.json",
        *(f"rejection_{reason}.json" for reason in (
            "unknown_authorization",
            "already_terminal",
            "out_of_cohort",
            "boot_not_accepted",
            "stale_seq",
            "endpoint_mismatch",
            "usage_regression",
            "usage_exceeds_cap",
        )),
    ]
    assert all(isinstance(json.loads(_literal(name)), dict) for name in names)
    assert _literal("heartbeat_request.json") == _literal("heartbeat_request_duplicate.json")
    assert _literal("heartbeat_response_accepted.json") == _literal(
        "heartbeat_response_duplicate.json"
    )


def test_heartbeat_accepts_updates_and_renews_with_greatest() -> None:
    db, _authorization = _seed()

    result = _heartbeat(db)

    assert {
        "accepted": result.accepted,
        "seq": result.seq,
        "expires_at_ms": result.expires_at_ms,
        "cap_micro": result.cap_micro,
        "running_micro": result.running_micro,
    } == _json("heartbeat_response_accepted.json")
    stored = db.gateway_authorizations["gwa-stage-d-fixture"]
    assert stored["heartbeat_seq"] == 1
    assert stored["started_at"] == NOW
    assert stored["selected_endpoint_id"] == "anthropic/test"
    assert db.reservations["reservation"]["expires_at"] == NOW + timedelta(seconds=300)


def test_heartbeat_renewal_never_shortens_a_later_expiry() -> None:
    db, _authorization = _seed()
    later_expiry = NOW + timedelta(seconds=600)
    db.reservations["reservation"]["expires_at"] = later_expiry

    assert _heartbeat(db).accepted

    assert db.reservations["reservation"]["expires_at"] == later_expiry


def test_heartbeat_running_charge_includes_frozen_receipt_and_app_fees() -> None:
    db, _authorization = _seed(
        app_markup_basis_points=1_250,
        receipt_fee_basis_points=1_200,
    )
    base = endpoint_cost_microdollars_from_document(
        _json("pricing_document.json"),
        "anthropic/test",
        100,
        10,
    )
    receipt_charge = signed_receipt_price_microdollars(base, 1_200)
    expected = receipt_charge + app_markup_microdollars(receipt_charge, 1_250)

    result = _heartbeat(db)

    assert result.accepted
    assert result.running_micro == expected


def test_heartbeat_rejects_a_monetary_overrun_without_renewing() -> None:
    db, _authorization = _seed(
        app_markup_basis_points=1_250,
        receipt_fee_basis_points=1_200,
    )
    expires_at = db.reservations["reservation"]["expires_at"]

    result = _heartbeat(db, usage=_usage(output_tokens=100))

    assert result.accepted is False
    assert result.reason == "usage_exceeds_cap"
    assert db.gateway_authorizations["gwa-stage-d-fixture"]["heartbeat_seq"] == 0
    assert db.reservations["reservation"]["expires_at"] == expires_at


def test_heartbeat_cap_is_the_estimate_not_the_reservation() -> None:
    """The reservation prices at most HOLD_OUTPUT_TOKENS of the budget
    (authorize_candidates.hold_output_tokens); the estimate prices the whole
    budget and is the spend ceiling. A stream past the reservation but
    within the estimate keeps going; one past the estimate is cut."""
    # The fixture's test endpoint prices 1,000,000 per million prompt and
    # 2,000,000 per million output tokens: a 100-token prompt and a
    # 131,072-token budget estimate 262,244; the reservation prices 16,384
    # output tokens, 32,868. 16,385 output tokens run to 32,870.
    db, _authorization = _seed(
        estimated_microdollars=262_244, credit_reserved_micro=32_868, stage_d_max_output_tokens=131_072,
    )

    within_the_estimate = _heartbeat(db, usage=_usage(output_tokens=16_385))
    assert within_the_estimate.accepted is True, within_the_estimate
    assert within_the_estimate.cap_micro == 262_244
    assert within_the_estimate.running_micro == 32_870

    past_the_estimate = _heartbeat(db, seq=2, usage=_usage(output_tokens=131_073), payload_hash="b" * 64)
    assert past_the_estimate.accepted is False
    assert past_the_estimate.reason == "usage_exceeds_cap"


def _flat_candidate(endpoint_id: str, input_rate: int, output_rate: int) -> dict[str, Any]:
    rates = {
        "input_micro_per_million": input_rate,
        "output_micro_per_million": output_rate,
        "cached_input_micro_per_million": input_rate // 10,
        "cache_creation_micro_per_million": input_rate * 5 // 4,
    }
    return {
        "endpoint_id": endpoint_id,
        "price_history_version": 1,
        "rates": rates,
        "tiers": [{"max_prompt_tokens": None, "rates": rates}],
        "request_fee_micro": 0,
        "rounding": "half_up_per_million",
    }


# claude-haiku-5.5's two routes as the catalog priced them on 2026-11-19:
# Anthropic direct 105,500/527,500 and Bedrock 116,050/580,250 microdollars
# a million prompt/output tokens. Both are Anthropic tokenizers, so the
# candidates' spread gives the cap almost no slack.
HAIKU_DIRECT = "anthropic/haiku-direct"
HAIKU_BEDROCK = "anthropic/haiku-bedrock"
HAIKU_DOCUMENT: dict[str, Any] = {
    "v": 1,
    "kind": "endpoint",
    "candidates": [
        _flat_candidate(HAIKU_DIRECT, 105_500, 527_500),
        _flat_candidate(HAIKU_BEDROCK, 116_050, 580_250),
    ],
}
# The enclave's default output budget (outputTokenEstimate) with no max_tokens.
DEFAULT_OUTPUT_BUDGET = 512


def _haiku_estimate(prompt_estimate: int, output_budget: int = DEFAULT_OUTPUT_BUDGET) -> int:
    """The authorization's estimate, Stage D's cap: the priciest
    candidate's price of the prompt estimate plus the output budget
    (authorize_candidates)."""
    return max(
        endpoint_cost_microdollars_from_document(
            HAIKU_DOCUMENT, candidate["endpoint_id"], prompt_estimate, output_budget
        )
        for candidate in HAIKU_DOCUMENT["candidates"]
    )


def _seed_haiku(prompt_estimate: int, **kwargs: Any) -> FakeSpannerDatabase:
    estimate = _haiku_estimate(prompt_estimate)
    db, _authorization = _seed(
        estimated_microdollars=estimate,
        credit_reserved_micro=estimate,
        stage_d_prompt_tokens=prompt_estimate,
        stage_d_max_output_tokens=DEFAULT_OUTPUT_BUDGET,
        pricing_snapshot=json.dumps(HAIKU_DOCUMENT, sort_keys=True, separators=(",", ":")),
        **kwargs,
    )
    return db


# The 2026-11-19 report's matrix on claude-haiku-5.5, as the heartbeat sees
# it. The prompt estimate is the enclave's EstimateInputTokens: len/4 of
# each message's content plus 4, with no tools. "Say hello in five words."
# is 24 characters: 6 + 4 = 10. The delivered prompt is the provider's
# count: the tool JSON, Anthropic's tool-use system prompt and a tokenizer
# finer than four characters a token. The cap is
# 116,050 x estimate + 580,250 x 512 per million, so a stream served by
# Anthropic direct was cut once 105,500 x delivered passed it: delivered >
# about 1.1 x estimate + 2,816 tokens, before the first output token. The
# heartbeat refused all five once a heartbeat carried the provider's prompt
# (a reply past 10 s or 256 tokens): its token check held the delivered
# prompt plus output to the estimate plus the budget.
REPORTED_PROMPTS = [
    # (case, prompt estimate, delivered prompt, cut before this change)
    ("one tool, 6,000-char description", 10, 1_900, False),
    ("one tool, 9,000-char description", 10, 2_900, True),
    ("13 tools, 27 KB of tool JSON", 10, 9_500, True),
    ("no tools, 24,000-char message", 6_004, 8_400, False),
    ("no tools, 40,000-char message", 10_004, 14_000, True),
]


@pytest.mark.parametrize(
    ("case", "prompt_estimate", "delivered_prompt", "was_cut"),
    REPORTED_PROMPTS,
    ids=[case for case, *_ in REPORTED_PROMPTS],
)
@pytest.mark.parametrize("endpoint_id", [HAIKU_DIRECT, HAIKU_BEDROCK])
def test_a_prompt_above_its_estimate_does_not_spend_the_output_budget(
    case: str, prompt_estimate: int, delivered_prompt: int, was_cut: bool, endpoint_id: str
) -> None:
    db = _seed_haiku(prompt_estimate)
    cap = _haiku_estimate(prompt_estimate)
    usage = _usage(input_tokens=delivered_prompt, output_tokens=3)
    running = endpoint_cost_microdollars_from_document(HAIKU_DOCUMENT, endpoint_id, delivered_prompt, 3)
    if endpoint_id == HAIKU_DIRECT:
        # The threshold the report measured: these are exactly the cases
        # whose running charge passed the cap on their first tokens.
        assert (running > cap) is was_cut, case

    result = _heartbeat(db, endpoint_id=endpoint_id, usage=usage)

    assert result.accepted is True, (case, result)
    assert result.cap_micro == cap
    assert result.running_micro == running


@pytest.mark.parametrize("endpoint_id", [HAIKU_DIRECT, HAIKU_BEDROCK])
def test_a_prompt_above_its_estimate_still_leaves_the_output_bounded(endpoint_id: str) -> None:
    """The allowance is the prompt's excess, never more output: past the
    budget a stream is still cut, whatever its prompt."""
    db = _seed_haiku(10)
    within = _heartbeat(
        db, endpoint_id=endpoint_id, usage=_usage(input_tokens=9_500, output_tokens=DEFAULT_OUTPUT_BUDGET)
    )
    assert within.accepted is True, within

    past = _heartbeat(
        db,
        seq=2,
        endpoint_id=endpoint_id,
        usage=_usage(input_tokens=9_500, output_tokens=DEFAULT_OUTPUT_BUDGET + 1),
        payload_hash="b" * 64,
    )
    assert past.accepted is False
    assert past.reason == "usage_exceeds_cap"


def test_the_prompt_allowance_is_priced_through_the_frozen_fee_layers() -> None:
    """The fixture's estimate, 300, prices a 100-token prompt and 100 output
    tokens. A 400-token prompt with 10 output tokens runs to 420 before
    fees: past the cap, within the cap plus the prompt's 300 excess. With a
    receipt fee and an app markup the running charge and the excess carry
    the same fees, so the stream is still within its ceiling."""
    db, _authorization = _seed(app_markup_basis_points=1_250, receipt_fee_basis_points=1_200)

    result = _heartbeat(db, usage=_usage(input_tokens=400, output_tokens=10))

    receipt_charge = signed_receipt_price_microdollars(420, 1_200)
    assert result.accepted is True, result
    assert result.cap_micro == 300
    assert result.running_micro == receipt_charge + app_markup_microdollars(receipt_charge, 1_250)


def test_a_cache_write_above_the_estimate_is_part_of_the_prompts_excess() -> None:
    """A cache write bills 1.25 times the input rate (the fixture's
    1,250,000): a prompt of 400 tokens, 300 of them cache-written, over the
    estimated 100 runs past the 300 cap at once, and stays within it plus the
    prompt's excess."""
    db, _authorization = _seed()
    usage = {**_usage(input_tokens=400, output_tokens=10), "cache_creation_input_tokens": 300}

    result = _heartbeat(db, usage=usage)

    assert result.accepted is True, result
    assert result.running_micro == 100 + 375 + 20


def test_exact_duplicate_replay_is_read_only_and_returns_same_response() -> None:
    db, _authorization = _seed()
    first = _heartbeat(db)
    update_calls = db.transaction_execute_update_calls
    versions = (
        db.gateway_authorization_versions["gwa-stage-d-fixture"],
        db.reservation_versions["reservation"],
    )

    replay = _heartbeat(db)

    assert replay == replace(first, replay=True, held_seq=1)
    assert db.transaction_execute_update_calls == update_calls
    assert versions == (
        db.gateway_authorization_versions["gwa-stage-d-fixture"],
        db.reservation_versions["reservation"],
    )


def test_started_at_and_selected_endpoint_are_write_once() -> None:
    db, _authorization = _seed()
    assert _heartbeat(db).accepted

    second = _heartbeat(
        db,
        seq=2,
        usage=_usage(output_tokens=20),
        payload_hash="b" * 64,
        started_at=NOW + timedelta(minutes=1),
    )

    assert second.accepted
    stored = db.gateway_authorizations["gwa-stage-d-fixture"]
    assert stored["started_at"] == NOW
    assert stored["selected_endpoint_id"] == "anthropic/test"


def test_second_priced_candidate_is_rejected_without_renewal() -> None:
    db, _authorization = _seed(
        heartbeat_seq=1,
        heartbeat_hash="a" * 64,
        delivered_usage=_usage(),
    )
    document = _json("pricing_document.json")
    document["candidates"].append(
        {**document["candidates"][0], "endpoint_id": "anthropic/second"}
    )
    stored = db.gateway_authorizations["gwa-stage-d-fixture"]
    stored["pricing_snapshot"] = json.dumps(document, sort_keys=True, separators=(",", ":"))
    expires_at = db.reservations["reservation"]["expires_at"]

    result = _heartbeat(
        db,
        seq=2,
        endpoint_id="anthropic/second",
        usage=_usage(output_tokens=20),
        payload_hash="b" * 64,
    )

    assert result.reason == "endpoint_mismatch"
    assert stored["heartbeat_seq"] == 1
    assert stored["selected_endpoint_id"] == "anthropic/test"
    assert db.reservations["reservation"]["expires_at"] == expires_at


@pytest.mark.parametrize(
    ("reason", "prepare", "call"),
    [
        (
            "unknown_authorization",
            lambda: FakeSpannerDatabase(now=NOW),
            lambda db: _heartbeat(db),
        ),
        (
            "already_terminal",
            lambda: _seed(settled=True)[0],
            lambda db: _heartbeat(db),
        ),
        (
            "out_of_cohort",
            lambda: _seed(cohort=False)[0],
            lambda db: _heartbeat(db),
        ),
        (
            "stale_seq",
            lambda: _seed(
                heartbeat_seq=2,
                heartbeat_hash="b" * 64,
                delivered_usage=_usage(output_tokens=20),
            )[0],
            lambda db: _heartbeat(db, seq=1),
        ),
        (
            "endpoint_mismatch",
            lambda: _seed(
                heartbeat_seq=1,
                heartbeat_hash="a" * 64,
                delivered_usage=_usage(),
            )[0],
            lambda db: _heartbeat(db, seq=2, endpoint_id="other", payload_hash="b" * 64),
        ),
        (
            "usage_regression",
            lambda: _seed(
                heartbeat_seq=1,
                heartbeat_hash="a" * 64,
                delivered_usage=_usage(output_tokens=10),
            )[0],
            lambda db: _heartbeat(
                db,
                seq=2,
                usage=_usage(output_tokens=9),
                payload_hash="b" * 64,
            ),
        ),
        (
            "usage_exceeds_cap",
            lambda: _seed()[0],
            lambda db: _heartbeat(db, usage=_usage(output_tokens=101)),
        ),
    ],
)
def test_each_transaction_rejection_reason(
    reason: str,
    prepare: Any,
    call: Any,
) -> None:
    result = call(prepare())
    assert result.accepted is False
    assert result.reason == reason
    rendered = gateway._heartbeat_rejection(reason)
    assert isinstance(rendered, HTTPException)
    assert rendered.detail == _json(f"rejection_{reason}.json")


def test_same_sequence_with_different_hash_is_stale() -> None:
    db, _authorization = _seed()
    assert _heartbeat(db).accepted
    result = _heartbeat(db, payload_hash="b" * 64)
    assert result.reason == "stale_seq"


@pytest.mark.parametrize(
    "component",
    [
        "input_tokens",
        "output_tokens",
        "cache_read_input_tokens",
        "cache_creation_input_tokens",
        "price_tier_input_tokens",
        "reasoning_tokens",
    ],
)
def test_every_usage_component_is_monotone(component: str) -> None:
    stored = _usage()
    stored[component] = 10
    attempted = dict(stored)
    attempted[component] = 9
    db, _authorization = _seed(
        heartbeat_seq=1,
        heartbeat_hash="a" * 64,
        delivered_usage=stored,
    )

    result = _heartbeat(
        db,
        seq=2,
        usage=attempted,
        payload_hash="b" * 64,
    )

    assert result.reason == "usage_regression"


def test_heartbeat_result_held_seq_and_owner_rule() -> None:
    """held_seq is set after the row is read open and in cohort; owner_rule is
    true only for the three owner rules, never for pricing, budget or SQL guards."""
    missing = _heartbeat(FakeSpannerDatabase(now=NOW))
    assert (missing.accepted, missing.reason, missing.held_seq, missing.owner_rule) == (
        False, "unknown_authorization", None, False,
    )

    db_no_res, _auth = _seed()
    db_no_res.reservations.clear()
    no_res = _heartbeat(db_no_res)
    assert (no_res.accepted, no_res.reason, no_res.held_seq, no_res.owner_rule) == (
        False, "unknown_authorization", None, False,
    )

    settled = _heartbeat(_seed(settled=True)[0])
    assert (settled.accepted, settled.reason, settled.held_seq, settled.owner_rule) == (
        False, "already_terminal", None, False,
    )

    no_cohort = _heartbeat(_seed(cohort=False)[0])
    assert (no_cohort.accepted, no_cohort.reason, no_cohort.held_seq, no_cohort.owner_rule) == (
        False, "out_of_cohort", None, False,
    )

    non_stream = heartbeat_gateway_atomic(
        _seed()[0],
        _ParamTypes,
        authorization_id="gwa-stage-d-fixture",
        seq=1,
        started_at=NOW,
        selected_endpoint_id="anthropic/test",
        usage=_usage(),
        heartbeat_hash="a" * 64,
        stream=False,
        grace_seconds=300,
        now=NOW,
    )
    assert (non_stream.accepted, non_stream.reason, non_stream.held_seq, non_stream.owner_rule) == (
        False, "out_of_cohort", None, False,
    )

    db, _auth = _seed()
    first = _heartbeat(db, seq=1)
    assert (first.accepted, first.replay, first.held_seq, first.owner_rule) == (True, False, 0, False)

    replay = _heartbeat(db, seq=1)
    assert (replay.accepted, replay.replay, replay.held_seq, replay.owner_rule) == (True, True, 1, False)

    second = _heartbeat(db, seq=2, usage=_usage(output_tokens=20), payload_hash="b" * 64)
    assert (second.accepted, second.replay, second.held_seq, second.owner_rule) == (True, False, 1, False)

    # Rule 1: stale_seq from a lower sequence or the same sequence with another hash.
    lower = _heartbeat(db, seq=1)
    assert (lower.accepted, lower.reason, lower.held_seq, lower.owner_rule) == (False, "stale_seq", 2, True)

    other_hash = _heartbeat(db, seq=2, usage=_usage(output_tokens=20), payload_hash="c" * 64)
    assert (other_hash.accepted, other_hash.reason, other_hash.held_seq, other_hash.owner_rule) == (
        False, "stale_seq", 2, True,
    )

    zero_seq = _heartbeat(_seed()[0], seq=0)
    assert (zero_seq.accepted, zero_seq.reason, zero_seq.held_seq, zero_seq.owner_rule) == (
        False, "stale_seq", 0, True,
    )
    zero_same_hash = _heartbeat(_seed(heartbeat_seq=0, heartbeat_hash="a" * 64)[0], seq=0, payload_hash="a" * 64)
    assert (
        zero_same_hash.accepted, zero_same_hash.reason, zero_same_hash.held_seq, zero_same_hash.owner_rule,
    ) == (False, "stale_seq", 0, True)

    # Rule 2: endpoint_mismatch on first heartbeat != 1 or a later different endpoint.
    not_one = _heartbeat(_seed()[0], seq=2)
    assert (not_one.accepted, not_one.reason, not_one.held_seq, not_one.owner_rule) == (
        False, "endpoint_mismatch", 0, True,
    )

    other_ep = _heartbeat(db, seq=3, endpoint_id="anthropic/other", usage=_usage(output_tokens=20), payload_hash="d" * 64)
    assert (other_ep.accepted, other_ep.reason, other_ep.held_seq, other_ep.owner_rule) == (
        False, "endpoint_mismatch", 2, True,
    )

    # Rule 3: usage_regression when any count drops below the held count.
    regressed = _heartbeat(db, seq=3, usage=_usage(output_tokens=19), payload_hash="e" * 64)
    assert (regressed.accepted, regressed.reason, regressed.held_seq, regressed.owner_rule) == (
        False, "usage_regression", 2, True,
    )

    # Non-owner refusals after the row is read open and in cohort keep held_seq with owner_rule=False.
    pricing_ep = _heartbeat(_seed()[0], seq=1, endpoint_id="anthropic/unpriced")
    assert (pricing_ep.accepted, pricing_ep.reason, pricing_ep.held_seq, pricing_ep.owner_rule) == (
        False, "endpoint_mismatch", 0, False,
    )

    token_cap = _heartbeat(_seed()[0], seq=1, usage=_usage(output_tokens=101))
    assert (token_cap.accepted, token_cap.reason, token_cap.held_seq, token_cap.owner_rule) == (
        False, "usage_exceeds_cap", 0, False,
    )

    db_low_cap, _auth = _seed(estimated_microdollars=10)
    money_cap = _heartbeat(db_low_cap, seq=1, usage=_usage(output_tokens=10))
    assert (money_cap.accepted, money_cap.reason, money_cap.held_seq, money_cap.owner_rule) == (
        False, "usage_exceeds_cap", 0, False,
    )

    # Lost SQL update guards are not owner rules.
    db_lost_auth, _auth = _seed(heartbeat_seq=1, heartbeat_hash="a" * 64, delivered_usage=_usage())
    real_run = db_lost_auth.run_in_transaction

    class _ZeroAuthUpdate:
        def __init__(self, inner: Any, target: str) -> None:
            self._inner = inner
            self._target = target

        def execute_sql(self, *args: Any, **kwargs: Any) -> Any:
            return self._inner.execute_sql(*args, **kwargs)

        def execute_update(self, sql: str, *args: Any, **kwargs: Any) -> int:
            if self._target in sql:
                return 0
            return int(self._inner.execute_update(sql, *args, **kwargs))

    def wrap_target(target: str) -> Any:
        def run_wrapped(fn: Any, *args: Any, **kwargs: Any) -> Any:
            return real_run(lambda txn: fn(_ZeroAuthUpdate(txn, target)), *args, **kwargs)
        return run_wrapped

    db_lost_auth.run_in_transaction = wrap_target("UPDATE tr_gateway_authorization")  # type: ignore[method-assign]
    lost_auth = _heartbeat(db_lost_auth, seq=2, usage=_usage(output_tokens=20), payload_hash="b" * 64)
    assert (lost_auth.accepted, lost_auth.reason, lost_auth.held_seq, lost_auth.owner_rule) == (
        False, "stale_seq", 1, False,
    )

    db_lost_res, _auth = _seed(heartbeat_seq=1, heartbeat_hash="a" * 64, delivered_usage=_usage())
    real_run = db_lost_res.run_in_transaction
    db_lost_res.run_in_transaction = wrap_target("UPDATE tr_reservation")  # type: ignore[method-assign]
    lost_res = _heartbeat(db_lost_res, seq=2, usage=_usage(output_tokens=20), payload_hash="b" * 64)
    assert (lost_res.accepted, lost_res.reason, lost_res.held_seq, lost_res.owner_rule) == (
        False, "already_terminal", 1, False,
    )


def _request(
    raw_header: str | None,
    *,
    method: str = "POST",
    path: str = "/v1/internal/gateway/heartbeat",
) -> Request:
    headers = [] if raw_header is None else [(b"x-tr-boot-auth", raw_header.encode())]
    return Request(
        {
            "type": "http",
            "method": method,
            "path": path,
            "headers": headers,
        }
    )


def _boot(kid: str, image_digest: str) -> tuple[Ed25519PrivateKey, GatewayBoot]:
    private = Ed25519PrivateKey.generate()
    return private, GatewayBoot(
        kid=kid,
        jwk={
            "kty": "OKP",
            "crv": "Ed25519",
            "x": b64url_encode(private.public_key().public_bytes_raw()),
        },
        approved=True,
        verified=True,
        image_digest=image_digest,
        attestation_kind="gcp-cs-jwt",
        registered_at="2026-09-02T00:00:00Z",
    )


def _boot_auth_header(
    private: Ed25519PrivateKey,
    boot: GatewayBoot,
    raw_body: bytes,
) -> str:
    signature = private.sign(
        boot_auth_digest("POST", "/v1/internal/gateway/heartbeat", raw_body)
    )
    return f"kid={boot.kid},sig={b64url_encode(signature)}"


def _gateway_heartbeat_store(
    stage_d_boot_kid: str | None,
    *boots: GatewayBoot,
) -> FakeSpannerDatabase:
    store, db = make_fake_store(request_record_write_mode="typed")
    db.now = NOW
    configure_store(store)
    _seed(stage_d_boot_kid=stage_d_boot_kid, database=db)
    for boot in boots:
        store.observe_gateway_boot(boot)
    return db


def _assert_heartbeat_state_unchanged(db: FakeSpannerDatabase) -> None:
    stored = db.gateway_authorizations["gwa-stage-d-fixture"]
    assert stored["heartbeat_seq"] == 0
    assert stored["delivered_usage"] is None


def test_heartbeat_boot_auth_uses_exact_literal_bytes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, _db = make_fake_store(request_record_write_mode="typed")
    configure_store(store)
    private = Ed25519PrivateKey.generate()
    public = private.public_key().public_bytes_raw()
    boot = GatewayBoot(
        kid="boot-stage-d",
        jwk={"kty": "OKP", "crv": "Ed25519", "x": b64url_encode(public)},
        approved=True,
        verified=True,
        image_digest="sha256:" + "12" * 32,
        attestation_kind="gcp-cs-jwt",
        registered_at="2026-09-02T00:00:00Z",
    )
    monkeypatch.setattr(
        SpannerStore,
        "get_gateway_boot",
        lambda _self, _kid: boot,
    )
    authorization = GatewayAuthorization(
        id="gwa-stage-d-fixture",
        workspace_id="workspace",
        key_hash="key",
        model_id="model",
        provider="anthropic",
        usage_type=UsageType.CREDITS,
        estimated_microdollars=300,
        stage_d_boot_kid=boot.kid,
    )
    monkeypatch.setattr(
        SpannerStore,
        "get_gateway_authorization",
        lambda _self, _authorization_id: authorization,
    )
    monkeypatch.setattr(
        SpannerStore,
        "heartbeat_gateway_typed",
        lambda _self, **_kwargs: HeartbeatResult(
            accepted=True,
            seq=1,
            expires_at_ms=1_788_307_500_000,
            cap_micro=300,
            running_micro=120,
        ),
    )
    raw = _literal("heartbeat_request.json")
    body = GatewayHeartbeatRequest.model_validate_json(raw)
    signature = private.sign(
        boot_auth_digest("POST", "/v1/internal/gateway/heartbeat", raw)
    )
    header = f"kid={boot.kid},sig={b64url_encode(signature)}"
    # Authorization binds the immutable kid. The now-live set is deliberately
    # absent and must not be consulted for an in-flight request.
    settings = Settings(environment="test")

    accepted = gateway._heartbeat_gateway_sync(_request(header), body, settings, raw, Compared())
    assert accepted == _json("heartbeat_response_accepted.json")

    wrong_kid_header = f"kid=other-boot,sig={b64url_encode(signature)}"
    with pytest.raises(HTTPException) as wrong_kid:
        gateway._heartbeat_gateway_sync(
            _request(wrong_kid_header), body, settings, raw, Compared()
        )
    assert wrong_kid.value.detail == _json("rejection_boot_not_accepted.json")

    with pytest.raises(HTTPException) as raised:
        gateway._heartbeat_gateway_sync(_request(header), body, settings, raw + b" ", Compared())
    assert raised.value.detail == _json("rejection_boot_not_accepted.json")


def test_heartbeat_rejects_valid_current_boot_when_persisted_kid_differs() -> None:
    _private_a, boot_a = _boot("boot-a", "sha256:" + "aa" * 32)
    private_b, boot_b = _boot("boot-b", "sha256:" + "bb" * 32)
    db = _gateway_heartbeat_store(boot_a.kid, boot_a, boot_b)
    raw = _literal("heartbeat_request.json")
    body = GatewayHeartbeatRequest.model_validate_json(raw)
    settings = Settings(
        environment="test",
        spend_lease_accepted_gcp_image_digests=boot_b.image_digest,
    )
    assert boot_b.image_digest in settings.stage_d_accepted_gcp_digests

    with pytest.raises(HTTPException) as raised:
        gateway._heartbeat_gateway_sync(
            _request(_boot_auth_header(private_b, boot_b, raw)), body, settings, raw, Compared()
        )

    assert raised.value.detail == _json("rejection_boot_not_accepted.json")
    _assert_heartbeat_state_unchanged(db)


def test_heartbeat_rejects_pre_stage_d_authorization_without_boot_kid() -> None:
    private_a, boot_a = _boot("boot-a", "sha256:" + "aa" * 32)
    db = _gateway_heartbeat_store(None, boot_a)
    raw = _literal("heartbeat_request.json")
    body = GatewayHeartbeatRequest.model_validate_json(raw)
    settings = Settings(
        environment="test",
        spend_lease_accepted_gcp_image_digests=boot_a.image_digest,
    )

    with pytest.raises(HTTPException) as raised:
        gateway._heartbeat_gateway_sync(
            _request(_boot_auth_header(private_a, boot_a, raw)), body, settings, raw, Compared()
        )

    assert raised.value.detail == _json("rejection_boot_not_accepted.json")
    _assert_heartbeat_state_unchanged(db)


def test_heartbeat_accepts_persisted_boot_kid_after_live_set_rotates() -> None:
    private_a, boot_a = _boot("boot-a", "sha256:" + "aa" * 32)
    _private_b, boot_b = _boot("boot-b", "sha256:" + "bb" * 32)
    db = _gateway_heartbeat_store(boot_a.kid, boot_a, boot_b)
    raw = _literal("heartbeat_request.json")
    body = GatewayHeartbeatRequest.model_validate_json(raw)
    settings = Settings(
        environment="test",
        spend_lease_accepted_gcp_image_digests=boot_b.image_digest,
    )
    assert boot_a.image_digest not in settings.stage_d_accepted_gcp_digests

    response = gateway._heartbeat_gateway_sync(
        _request(_boot_auth_header(private_a, boot_a, raw)), body, settings, raw, Compared()
    )

    assert response["accepted"] is True
    stored = db.gateway_authorizations["gwa-stage-d-fixture"]
    assert stored["heartbeat_seq"] == 1
    assert json.loads(stored["delivered_usage"]) == _usage()


def test_heartbeat_flag_defaults_on_and_can_disable_endpoint() -> None:
    assert Settings(environment="test").stage_d_heartbeat_enabled is True
    settings = Settings(environment="test", stage_d_heartbeat_enabled=False)
    assert settings.stage_d_heartbeat_enabled is False


def test_disposition_lookup_uses_heartbeat_boot_verifier_and_literal_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, _db = make_fake_store(request_record_write_mode="typed")
    configure_store(store)
    private = Ed25519PrivateKey.generate()
    boot = GatewayBoot(
        kid="boot-stage-d-disposition",
        jwk={
            "kty": "OKP",
            "crv": "Ed25519",
            "x": b64url_encode(private.public_key().public_bytes_raw()),
        },
        approved=True,
        verified=True,
        image_digest="sha256:" + "34" * 32,
        attestation_kind="gcp-cs-jwt",
        registered_at="2026-09-02T00:00:00Z",
    )
    authorization = GatewayAuthorization(
        id="gwa-stage-d-fixture",
        workspace_id="workspace",
        key_hash="key",
        model_id="model",
        provider="anthropic",
        usage_type=UsageType.CREDITS,
        estimated_microdollars=300,
        settled=True,
        finalization_outcome="reaped_snapshot",
        finalized_cost_microdollars=120,
        stage_d_boot_kid=boot.kid,
    )
    monkeypatch.setattr(
        SpannerStore,
        "get_gateway_boot",
        lambda _self, _kid: boot,
    )
    monkeypatch.setattr(
        SpannerStore,
        "get_gateway_authorization",
        lambda _self, _authorization_id: authorization,
    )
    path = "/v1/internal/gateway/authorizations/gwa-stage-d-fixture/disposition"
    signature = private.sign(boot_auth_digest("GET", path, b""))
    header = f"kid={boot.kid},sig={b64url_encode(signature)}"
    settings = Settings(environment="test")

    response = gateway._gateway_authorization_disposition_sync(
        _request(header, method="GET", path=path),
        authorization.id,
        settings,
        b"",
    )

    assert response == _json("disposition_lookup_response.json")


def test_canonical_fixture_hash_is_stable() -> None:
    body = GatewayHeartbeatRequest.model_validate_json(_literal("heartbeat_request.json"))
    canonical = json.dumps(
        body.model_dump(exclude_none=True), sort_keys=True, separators=(",", ":")
    ).encode()
    assert hashlib.sha256(canonical).hexdigest() == (
        "a6d2b037f55f15955961bc4c875d059617ee0fb0b15d771f927329c153be7e45"
    )


def _seed_reaper_counters(db: FakeSpannerDatabase, *, hold: int = 300) -> None:
    db.typed.setdefault(CREDIT_BALANCE_TABLE, {})[("workspace", 0)] = {
        "workspace_id": "workspace",
        "shard": 0,
        "total_credits": 1_000,
        "total_usage": 0,
        "reserved": hold,
        "source_updated_at": None,
        "updated_at": None,
    }
    db.typed.setdefault(KEY_LIMIT_TABLE, {})[("key", 0)] = {
        "key_hash": "key",
        "shard": 0,
        "limit_microdollars": 1_000,
        "include_byok": True,
        "usage": 0,
        "byok_usage": 0,
        "reserved": hold,
        "day_usage": 0,
        "day_start": None,
        "week_usage": 0,
        "week_start": None,
        "month_usage": 0,
        "month_start": None,
    }


def test_reaper_strong_reread_skips_a_heartbeat_renewed_after_scan(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db, _authorization = _seed()
    _seed_reaper_counters(db)
    reap_now = NOW + timedelta(seconds=31)
    real_finalize = authorize_mod._finalize_reaped_reservation_atomic
    calls = 0

    def renew_then_finalize(*args: Any, **kwargs: Any) -> Any:
        nonlocal calls
        calls += 1
        assert _heartbeat(db).accepted
        return real_finalize(*args, **kwargs)

    monkeypatch.setattr(
        authorize_mod,
        "_finalize_reaped_reservation_atomic",
        renew_then_finalize,
    )

    result = reap_expired_reservations_result(
        db,
        _ParamTypes,
        now=reap_now,
        snapshot_booking_enabled=True,
    )

    assert calls == 1
    assert result.count == 0
    assert result.outcome_counts == {
        SettleOutcome.NOT_ELIGIBLE: 1,
        SettleOutcome.OUTBOX_GUARDED: 0,
        SettleOutcome.GUARD_LOST: 0,
        SettleOutcome.ERROR: 0,
        SettleOutcome.LEASED: 0,
        SettleOutcome.ORPHAN_CLOSED: 0,
        "refunded": 0,
        "snapshot_booked": 0,
    }
    assert db.reservations["reservation"]["settled"] is False
    assert db.reservations["reservation"]["expires_at"] > reap_now
    assert db.typed[CREDIT_BALANCE_TABLE][("workspace", 0)]["reserved"] == 300


def test_reaper_claim_guard_records_renewal_after_strong_reread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db, _authorization = _seed()
    _seed_reaper_counters(db)
    reap_now = NOW + timedelta(seconds=31)
    renewed_expiry = reap_now + timedelta(minutes=5)
    real_claim = counter_dml.claim_reservation
    calls = 0

    def renew_then_claim(
        transaction: Any,
        param_types: Any,
        reservation_id: str,
        **kwargs: Any,
    ) -> bool:
        nonlocal calls
        calls += 1
        pinned = transaction.row_snapshots[("res", reservation_id)]
        assert pinned is not None
        pinned["expires_at"] = renewed_expiry
        db.reservations[reservation_id]["expires_at"] = renewed_expiry
        return real_claim(
            transaction,
            param_types,
            reservation_id,
            **kwargs,
        )

    monkeypatch.setattr(counter_dml, "claim_reservation", renew_then_claim)

    result = reap_expired_reservations_result(
        db,
        _ParamTypes,
        now=reap_now,
        snapshot_booking_enabled=True,
    )

    assert calls == 1
    assert result.count == 0
    assert result.not_eligible == 0
    assert result.guard_lost == 1
    assert result.errors == 0
    assert result.refunded == 0
    assert result.snapshot_bookings == 0
    assert db.reservations["reservation"]["settled"] is False
    assert db.reservations["reservation"]["expires_at"] == renewed_expiry
    assert db.typed[CREDIT_BALANCE_TABLE][("workspace", 0)]["reserved"] == 300
    assert db.typed[CREDIT_BALANCE_TABLE][("workspace", 0)]["total_usage"] == 0
    assert db.typed[KEY_LIMIT_TABLE][("key", 0)]["reserved"] == 300
    assert db.typed[KEY_LIMIT_TABLE][("key", 0)]["usage"] == 0
    assert db.gateway_authorizations["gwa-stage-d-fixture"]["settled"] is False


@pytest.mark.parametrize("status", ["pending", "dead"])
def test_reaper_atomic_guards_one_pending_or_dead_outbox_row(status: str) -> None:
    db, _authorization = _seed()
    _seed_reaper_counters(db)
    assert _heartbeat(db).accepted
    db.settle_outbox[("gwa-stage-d-fixture", "settle")] = {
        "authorization_id": "gwa-stage-d-fixture",
        "intent_kind": "settle",
        "status": status,
    }
    reservation_before = dict(db.reservations["reservation"])
    authorization_before = dict(db.gateway_authorizations["gwa-stage-d-fixture"])
    credit_before = dict(db.typed[CREDIT_BALANCE_TABLE][("workspace", 0)])
    key_before = dict(db.typed[KEY_LIMIT_TABLE][("key", 0)])

    result = authorize_mod._finalize_reaped_reservation_atomic(
        db,
        _ParamTypes,
        reservation_id="reservation",
        reap_now=NOW + timedelta(seconds=301),
        guard_outbox=True,
        snapshot_booking_enabled=True,
        operational_analytics_outbox=None,
    )

    assert len(db.settle_outbox) == 1
    assert result.outcome == SettleOutcome.OUTBOX_GUARDED
    assert result.snapshot_booked is False
    assert db.reservations["reservation"] == reservation_before
    assert db.gateway_authorizations["gwa-stage-d-fixture"] == authorization_before
    assert db.typed[CREDIT_BALANCE_TABLE][("workspace", 0)] == credit_before
    assert db.typed[KEY_LIMIT_TABLE][("key", 0)] == key_before
    assert db.generation_records == {}


def test_reaper_atomic_release_approved_outbox_row_is_not_a_guard() -> None:
    db, _authorization = _seed()
    _seed_reaper_counters(db)
    assert _heartbeat(db).accepted
    db.settle_outbox[("gwa-stage-d-fixture", "settle")] = {
        "authorization_id": "gwa-stage-d-fixture",
        "intent_kind": "settle",
        "status": "release_approved",
    }

    result = authorize_mod._finalize_reaped_reservation_atomic(
        db,
        _ParamTypes,
        reservation_id="reservation",
        reap_now=NOW + timedelta(seconds=301),
        guard_outbox=True,
        snapshot_booking_enabled=True,
        operational_analytics_outbox=None,
    )

    assert len(db.settle_outbox) == 1
    assert result.outcome == SettleOutcome.SETTLED
    assert result.snapshot_booked is True
    assert db.reservations["reservation"]["settled"] is True
    assert db.gateway_authorizations["gwa-stage-d-fixture"][
        "finalization_outcome"
    ] == "reaped_snapshot"


def test_reaper_snapshot_books_the_frozen_pricing_function_and_generation() -> None:
    db, authorization = _seed()
    model = Model(id="model", name="Test", provider="anthropic", context_length=4096)
    endpoint = ModelEndpoint(
        id="anthropic/test", model_id=model.id, provider="anthropic", usage_type="Credits",
    )
    authorize_data = gateway._gateway_authorize_response(
        authorization=authorization,
        workspace_id=authorization.workspace_id,
        key_hash=authorization.key_hash,
        model=model,
        endpoint=endpoint,
        requested_model_id=model.id,
        model_usage_type=UsageType.CREDITS,
        limit_usage_type=UsageType.CREDITS,
        estimate=authorization.estimated_microdollars,
        credit_reservation_id=authorization.credit_reservation_id,
        byok_config=None,
        region="us-central1",
        settings=Settings(environment="test"),
        broadcast_destinations=[],
        endpoint_candidates=[(model, endpoint)],
        idempotent_replay=False,
        custom_model=None,
    )["data"]
    _seed_reaper_counters(db)
    assert _heartbeat(db).accepted
    reap_now = NOW + timedelta(seconds=301)
    document = _json("pricing_document.json")
    expected = endpoint_cost_microdollars_from_document(
        document,
        "anthropic/test",
        100,
        10,
    )

    result = reap_expired_reservations_result(
        db,
        _ParamTypes,
        now=reap_now,
        snapshot_booking_enabled=True,
    )

    assert expected == 120
    assert result.count == 1
    assert result.released_hold_micro == 300
    assert result.started_markers == 1
    assert result.snapshot_bookings == 1
    assert result.refunded == 0
    assert result.outcome_counts["snapshot_booked"] == 1
    assert db.reservations["reservation"]["actual_micro"] == expected
    credit = db.typed[CREDIT_BALANCE_TABLE][("workspace", 0)]
    assert credit["reserved"] == 0
    assert credit["total_usage"] == expected
    stored = db.gateway_authorizations["gwa-stage-d-fixture"]
    assert stored["finalization_outcome"] == "reaped_snapshot"
    assert stored["finalized_cost_microdollars"] == expected
    assert stored["payload"] is not None
    assert len(db.generation_records) == 1
    generation = json.loads(next(iter(db.generation_records.values()))["payload"])
    assert generation["id"] == authorize_data["generation_id"]
    assert generation["settled_from"] == "heartbeat"
    assert generation["usage_estimated"] is True
    assert generation["tokens_prompt"] == 100
    assert generation["tokens_completion"] == 10


def test_reaper_snapshot_preserves_downstream_fees_and_app_payout() -> None:
    db, _authorization = _seed(
        app_markup_basis_points=1_250,
        receipt_fee_basis_points=1_200,
    )
    _seed_reaper_counters(db)
    heartbeat = _heartbeat(db)
    assert heartbeat.accepted
    assert heartbeat.running_micro is not None

    result = reap_expired_reservations_result(
        db,
        _ParamTypes,
        now=NOW + timedelta(seconds=301),
        snapshot_booking_enabled=True,
    )

    charge = heartbeat.running_micro
    markup = app_markup_microdollars_from_charge(charge, 1_250)
    payout = app_markup_owner_share_microdollars(markup)
    assert result.snapshot_bookings == 1
    assert db.reservations["reservation"]["actual_micro"] == charge
    assert db.typed[CREDIT_BALANCE_TABLE][("workspace", 0)]["total_usage"] == charge
    generation = json.loads(next(iter(db.generation_records.values()))["payload"])
    assert generation["total_cost_microdollars"] == charge
    assert generation["app_markup_microdollars"] == markup
    movement_id = app_markup_payout_event_id("gwa-stage-d-fixture")
    movement = db.typed["tr_credit_movement"][("user:owner-stage-d", movement_id)]
    assert movement["amount_microdollars"] == payout
    assert movement["custom_model_id"] == "app-stage-d"
    assert db.typed["tr_earnings_balance"][("owner-stage-d", 0)][
        "total_earned"
    ] == payout

def test_reaper_flag_off_refunds_started_request_without_nulling_payload() -> None:
    db, _authorization = _seed()
    _seed_reaper_counters(db)
    assert _heartbeat(db).accepted

    result = reap_expired_reservations_result(
        db,
        _ParamTypes,
        now=NOW + timedelta(seconds=301),
        snapshot_booking_enabled=False,
    )

    assert result.count == 1
    assert result.started_markers == 1
    assert result.snapshot_bookings == 0
    assert result.refunded == 1
    assert result.outcome_counts["refunded"] == 1
    assert db.generation_records == {}
    assert db.reservations["reservation"]["actual_micro"] == 0
    assert db.typed[CREDIT_BALANCE_TABLE][("workspace", 0)]["total_usage"] == 0
    stored = db.gateway_authorizations["gwa-stage-d-fixture"]
    assert stored["finalization_outcome"] == "refunded"
    payload = json.loads(stored["payload"])
    assert payload["pricing_snapshot"] == _literal("pricing_document.json").decode().strip()
    assert payload["selected_endpoint_id"] == "anthropic/test"
    assert payload["delivered_usage"] is not None


def test_reaper_zero_hold_delivered_prompt_books_both_counters_and_expiry_books_zero() -> None:
    db, _authorization = _seed(
        estimated_microdollars=0,
        credit_reserved_micro=0,
        stage_d_prompt_tokens=0,
        stage_d_max_output_tokens=0,
    )
    _seed_reaper_counters(db, hold=0)
    assert _heartbeat(db, usage=_usage(input_tokens=100, output_tokens=0)).accepted

    result = reap_expired_reservations_result(
        db,
        _ParamTypes,
        now=NOW + timedelta(seconds=301),
        snapshot_booking_enabled=True,
    )
    assert (result.count, result.snapshot_bookings, result.released_hold_micro) == (1, 1, 0)
    assert db.reservations["reservation"]["actual_micro"] == 100
    credit = db.typed[CREDIT_BALANCE_TABLE][("workspace", 0)]
    key_row = db.typed[KEY_LIMIT_TABLE][("key", 0)]
    assert (credit["reserved"], credit["total_usage"]) == (0, 100)
    assert (key_row["reserved"], key_row["usage"]) == (0, 100)

    # Ordinary expiry with no heartbeat still books zero on both counters.
    db_exp, _ = _seed(
        estimated_microdollars=0,
        credit_reserved_micro=0,
        stage_d_prompt_tokens=0,
        stage_d_max_output_tokens=0,
    )
    _seed_reaper_counters(db_exp, hold=0)
    expired = reap_expired_reservations_result(
        db_exp,
        _ParamTypes,
        now=NOW + timedelta(seconds=301),
        snapshot_booking_enabled=True,
    )
    assert (expired.count, expired.snapshot_bookings, expired.refunded) == (1, 0, 1)
    assert db_exp.reservations["reservation"]["actual_micro"] == 0
    assert db_exp.typed[CREDIT_BALANCE_TABLE][("workspace", 0)]["total_usage"] == 0
    assert db_exp.typed[KEY_LIMIT_TABLE][("key", 0)]["usage"] == 0

    # Snapshot booking disabled still books zero even for a started zero-hold stream.
    db_off, _ = _seed(
        estimated_microdollars=0,
        credit_reserved_micro=0,
        stage_d_prompt_tokens=0,
        stage_d_max_output_tokens=0,
    )
    _seed_reaper_counters(db_off, hold=0)
    assert _heartbeat(db_off, usage=_usage(input_tokens=100, output_tokens=0)).accepted
    off = reap_expired_reservations_result(
        db_off,
        _ParamTypes,
        now=NOW + timedelta(seconds=301),
        snapshot_booking_enabled=False,
    )
    assert (off.count, off.snapshot_bookings, off.refunded) == (1, 0, 1)
    assert db_off.reservations["reservation"]["actual_micro"] == 0
    assert db_off.typed[CREDIT_BALANCE_TABLE][("workspace", 0)]["total_usage"] == 0
    assert db_off.typed[KEY_LIMIT_TABLE][("key", 0)]["usage"] == 0


def test_reaper_counts_the_monitors_released_hold_apart_from_a_customers() -> None:
    """Three expired holds in one pass. The monitor's and a customer's are each
    released, and counted once under their own counter; a monitor's stream
    ended at its snapshot is charged it, and counted under neither."""
    db, _started = _seed(tags=MONITOR_TAGS)
    _seed(database=db, suffix="-monitor", tags=MONITOR_TAGS)
    _seed(database=db, suffix="-customer", tags={"purpose": "checkout"})
    _seed_reaper_counters(db, hold=900)
    assert _heartbeat(db).accepted

    result = reap_expired_reservations_result(
        db,
        _ParamTypes,
        now=NOW + timedelta(seconds=301),
        snapshot_booking_enabled=True,
    )

    assert (result.count, result.snapshot_bookings, result.refunded) == (3, 1, 2)
    assert result.synthetic_refunded == 1
    assert settle_outbox_drain._released_at_expiry(result) == {
        "gateway_hold_released_expired_total": 1,
        "gateway_hold_released_expired_synthetic_total": 1,
    }


@pytest.mark.parametrize(
    "row",
    ["no tags", "empty tags", "another purpose", "a list", "a string", "null", "no payload", "no typed row"],
)
def test_reaper_counts_a_hold_it_cannot_tell_is_the_monitors_as_a_customers(row: str) -> None:
    db, authorization = _seed(tags=MONITOR_TAGS)
    _seed_reaper_counters(db)
    stored = db.gateway_authorizations[authorization.id]
    if row == "no typed row":
        # A legacy authorization: the reaper has no typed row to read.
        del db.gateway_authorizations[authorization.id]
    elif row == "no payload":
        stored["payload"] = None
    elif row == "no tags":
        payload = json.loads(stored["payload"])
        del payload["tags"]
        stored["payload"] = json.dumps(payload)
    else:
        tags = {
            "empty tags": {},
            "another purpose": {"purpose": "synthetic"},
            "a list": ["purpose", "synthetic_monitoring"],
            "a string": "synthetic_monitoring",
            "null": None,
        }[row]
        stored["payload"] = json.dumps({**json.loads(stored["payload"]), "tags": tags})

    result = reap_expired_reservations_result(db, _ParamTypes, now=NOW + timedelta(seconds=31))

    assert (result.count, result.errors) == (1, 0)
    assert result.synthetic_refunded == 0
    assert settle_outbox_drain._released_at_expiry(result) == {
        "gateway_hold_released_expired_total": 1,
        "gateway_hold_released_expired_synthetic_total": 0,
    }


@pytest.mark.parametrize("tags", [MONITOR_TAGS, {"purpose": "checkout"}], ids=["monitor", "customer"])
@pytest.mark.parametrize(
    ("started", "charge", "outcome"),
    [(False, 0, "refunded"), (True, 120, "reaped_snapshot")],
    ids=["released", "snapshot"],
)
def test_reaper_runs_and_books_for_either_kind_what_it_did_before_it_told_them_apart(
    monkeypatch: pytest.MonkeyPatch, tags: dict[str, str], started: bool, charge: int, outcome: str,
) -> None:
    """Telling the monitor's hold adds no read and no write, and moves no money.
    reaper_one_hold_statements.json is every statement of a pass over one
    started hold, recorded on main before the reaper told the kinds apart; a
    hold with nothing booked runs the same less the generation's insert."""
    db, authorization = _seed(tags=tags)
    _seed_reaper_counters(db)
    if started:
        assert _heartbeat(db).accepted
    statements: list[Any] = []
    for owner, call in (
        (_FakeSnapshot, "snapshot.execute_sql"),
        (_FakeTransaction, "transaction.execute_sql"),
        (_FakeTransaction, "transaction.execute_update"),
        (_FakeTransaction, "transaction.batch_update"),
    ):
        name = call.split(".")[1]

        def record(
            self: Any, sql: Any, *args: Any,
            _call: str = call, _real: Any = getattr(owner, name), **kwargs: Any,
        ) -> Any:
            # The fake runs execute_sql's THEN RETURN by its own execute_update.
            if _call != "transaction.execute_update" or "THEN RETURN" not in sql:
                statements.append([_call, sql if isinstance(sql, str) else [entry[0] for entry in sql]])
            return _real(self, sql, *args, **kwargs)

        monkeypatch.setattr(owner, name, record)
    transactions = len(db.transaction_tags)
    reap_now = NOW + timedelta(seconds=301)

    result = reap_expired_reservations_result(
        db, _ParamTypes, now=reap_now, snapshot_booking_enabled=True
    )

    from tests.zero_reap_read_trace import normalize_zero_reap_read_sql

    normalized_statements: list[Any] = []
    normalized_reads = 0
    for call_name, stmt in statements:
        if isinstance(stmt, str):
            norm_sql, changed = normalize_zero_reap_read_sql(stmt, parameter_types=_ParamTypes)
            normalized_reads += int(changed)
            normalized_statements.append([call_name, norm_sql])
        else:
            normalized_statements.append([call_name, stmt])
    assert normalized_reads == 1
    assert normalized_statements == [
        entry for entry in _json("reaper_one_hold_statements.json")
        if started or not entry[1].startswith("INSERT INTO tr_generation ")
    ]
    assert db.transaction_tags[transactions:] == ["tr_reap_snapshot_finalize"]
    assert (result.count, result.released_hold_micro, result.errors) == (1, 300, 0)
    reservation = db.reservations["reservation"]
    assert {name: reservation[name] for name in (
        "settled", "settled_usage_type", "actual_micro", "terminal_at",
        "credit_reserved_micro", "key_reserved_micro",
    )} == {
        "settled": True, "settled_usage_type": "Credits", "actual_micro": charge, "terminal_at": reap_now,
        "credit_reserved_micro": 300, "key_reserved_micro": 300,
    }
    credit = db.typed[CREDIT_BALANCE_TABLE][("workspace", 0)]
    assert (credit["total_credits"], credit["total_usage"], credit["reserved"]) == (1_000, charge, 0)
    key = db.typed[KEY_LIMIT_TABLE][("key", 0)]
    assert [key[name] for name in ("usage", "day_usage", "week_usage", "month_usage")] == [charge] * 4
    assert (key["byok_usage"], key["reserved"]) == (0, 0)
    stored = db.gateway_authorizations[authorization.id]
    assert (stored["settled"], stored["finalization_outcome"], stored["finalized_cost_microdollars"]) == (
        True, outcome, charge)
    assert stored["terminal_at"] == reap_now
    booked = [json.loads(record["payload"]) for record in db.generation_records.values()]
    assert [(g["total_cost_microdollars"], g["settled_from"], g["synthetic"]) for g in booked] == (
        [(charge, "heartbeat", False)] if started else [])
    assert (db.settle_outbox, db.analytics_outbox, db.operational_analytics_outbox) == ({}, [], [])


def test_the_drain_counts_each_hold_once_through_a_retry_and_a_row_that_fails_part_way(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    """One pass over both kinds. A transaction aborted at its commit runs again
    and its hold is counted once; a row that fails with writes pending is
    rolled back and counted only by the later pass that releases it."""
    store, db = make_fake_store()
    configure_store(store)
    for suffix, tags in (
        ("-monitor-failed", MONITOR_TAGS),
        ("-customer-failed", {}),
        ("-monitor-retried", MONITOR_TAGS),
        ("-customer-retried", {}),
        ("-customer", {}),
    ):
        _seed(database=db, suffix=suffix, tags=tags)
    _seed_reaper_counters(db, hold=1_500)
    real_commit, real_retention = FakeSpannerDatabase._try_commit, authorize_mod.complete_gateway_authorization_retention
    aborted: list[str] = []
    failed: list[str] = []

    def abort_once(self: Any, transaction: Any) -> bool:
        for write in transaction.pending_writes:
            if write[0] == "update_reservation" and write[1].endswith("-retried") and write[1] not in aborted:
                aborted.append(write[1])
                return False
        return real_commit(self, transaction)

    def fail_part_way(transaction: Any, param_types: Any, authorization_id: str, **kwargs: Any) -> int:
        if authorization_id.endswith("-failed"):
            # The claim and the finalization are already pending.
            assert transaction.pending_writes
            failed.append(authorization_id)
            raise RuntimeError("the row fails part way")
        return real_retention(transaction, param_types, authorization_id, **kwargs)

    def drained() -> tuple[int, list[str]]:
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger=settle_outbox_drain.__name__):
            reaped = settle_outbox_drain.drain_settle_outbox(10)["reaped"]
        return reaped, [line for line in caplog.messages if line.startswith("metric=gateway_hold_released")]

    customers = "metric=gateway_hold_released_expired_total value=1"
    monitors = "metric=gateway_hold_released_expired_synthetic_total value=1"
    monkeypatch.setattr(FakeSpannerDatabase, "_try_commit", abort_once)
    with monkeypatch.context() as patch:
        patch.setattr(authorize_mod, "complete_gateway_authorization_retention", fail_part_way)
        assert drained() == (3, [customers, customers, monitors])
    assert sorted(aborted) == ["reservation-customer-retried", "reservation-monitor-retried"]
    assert sorted(failed) == ["gwa-stage-d-fixture-customer-failed", "gwa-stage-d-fixture-monitor-failed"]
    assert [rid for rid, row in db.reservations.items() if not row["settled"]] == [
        "reservation-monitor-failed", "reservation-customer-failed"]
    assert db.typed[CREDIT_BALANCE_TABLE][("workspace", 0)]["reserved"] == 600

    assert drained() == (2, [customers, monitors])
    assert drained() == (0, [])
    assert db.typed[CREDIT_BALANCE_TABLE][("workspace", 0)]["reserved"] == 0


@pytest.mark.parametrize(
    "guard_name",
    [
        "mark_gateway_authorization_settled",
        "complete_reservation_retention",
        "complete_gateway_authorization_retention",
    ],
)
def test_reaper_lost_write_guard_rolls_back_every_money_write(
    monkeypatch: pytest.MonkeyPatch,
    guard_name: str,
) -> None:
    db, _authorization = _seed()
    _seed_reaper_counters(db)
    assert _heartbeat(db).accepted
    monkeypatch.setattr(authorize_mod, guard_name, lambda *_args, **_kwargs: 0)

    result = reap_expired_reservations_result(
        db,
        _ParamTypes,
        now=NOW + timedelta(seconds=301),
        snapshot_booking_enabled=True,
    )

    assert result.count == 0
    assert result.guard_lost == 1
    assert result.errors == 0
    assert db.reservations["reservation"]["settled"] is False
    assert db.typed[CREDIT_BALANCE_TABLE][("workspace", 0)]["reserved"] == 300
    assert db.typed[CREDIT_BALANCE_TABLE][("workspace", 0)]["total_usage"] == 0
    assert db.gateway_authorizations["gwa-stage-d-fixture"]["settled"] is False
    assert db.generation_records == {}


def _seed_orphaned_reservation(*, hold: int) -> FakeSpannerDatabase:
    """A settled authorization whose reservation row was never claimed: the
    shape a pilot lease settled before #1793 left behind."""
    db, _authorization = _seed(settled=True, credit_reserved_micro=hold)
    db.reservations["reservation"]["settled"] = False
    db.gateway_authorizations["gwa-stage-d-fixture"]["settled"] = True
    _seed_reaper_counters(db, hold=hold)
    return db


def test_reaper_closes_an_orphaned_zero_hold_reservation_and_books_nothing() -> None:
    db = _seed_orphaned_reservation(hold=0)
    reap_now = NOW + timedelta(seconds=31)

    result = reap_expired_reservations_result(db, _ParamTypes, now=reap_now)

    assert result.orphans_closed == 1
    assert result.outcome_counts[SettleOutcome.ORPHAN_CLOSED] == 1
    assert result.count == 0
    assert result.guard_lost == 0
    assert result.errors == 0
    assert result.released_hold_micro == 0
    reservation = db.reservations["reservation"]
    assert reservation["settled"] is True
    assert reservation["actual_micro"] == 0
    assert reservation["terminal_at"] == reap_now
    assert db.typed[CREDIT_BALANCE_TABLE][("workspace", 0)]["reserved"] == 0
    assert db.typed[CREDIT_BALANCE_TABLE][("workspace", 0)]["total_usage"] == 0
    assert db.typed[KEY_LIMIT_TABLE][("key", 0)]["usage"] == 0
    assert db.generation_records == {}

    again = reap_expired_reservations_result(
        db, _ParamTypes, now=reap_now + timedelta(minutes=5)
    )
    assert again.orphans_closed == 0
    assert again.guard_lost == 0


def test_reaper_leaves_a_settled_authorizations_held_reservation_guard_lost() -> None:
    db = _seed_orphaned_reservation(hold=300)

    result = reap_expired_reservations_result(
        db, _ParamTypes, now=NOW + timedelta(seconds=31)
    )

    assert result.orphans_closed == 0
    assert result.guard_lost == 1
    assert db.reservations["reservation"]["settled"] is False
    assert db.typed[CREDIT_BALANCE_TABLE][("workspace", 0)]["reserved"] == 300
    assert db.typed[KEY_LIMIT_TABLE][("key", 0)]["reserved"] == 300


def test_reaper_orphan_retention_guard_rolls_back_the_claim(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = _seed_orphaned_reservation(hold=0)
    monkeypatch.setattr(
        authorize_mod, "complete_reservation_retention", lambda *_args, **_kwargs: 0
    )

    result = reap_expired_reservations_result(
        db, _ParamTypes, now=NOW + timedelta(seconds=31)
    )

    assert result.orphans_closed == 0
    assert result.guard_lost == 1
    assert db.reservations["reservation"]["settled"] is False


def test_refund_before_reap_wins_the_reservation_and_authorization_guards() -> None:
    db, authorization = _seed()
    _seed_reaper_counters(db)
    authorization.record_finalization(
        success=False,
        actual_microdollars=0,
        selected_usage_type=UsageType.CREDITS,
        generation=None,
    )
    refunded = typed_finalize_atomic(
        db,
        _ParamTypes,
        reservation_id="reservation",
        authorization_id=authorization.id,
        success=False,
        actual_micro=0,
        settled_usage_type="Credits",
        now=NOW + timedelta(seconds=1),
        outbox_available=True,
        authorization=authorization,
        auth_body_settled=json_body(authorization),
    )
    assert refunded["outcome"] == "settled"

    reaped = reap_expired_reservations_result(
        db,
        _ParamTypes,
        now=NOW + timedelta(seconds=301),
        snapshot_booking_enabled=True,
    )

    assert reaped.count == 0
    assert db.reservations["reservation"]["actual_micro"] == 0
    assert db.gateway_authorizations[authorization.id]["finalization_outcome"] == "refunded"


def test_disposition_mapping_covers_every_terminal_and_deferred_state() -> None:
    _db, authorization = _seed()
    assert gateway._current_disposition(authorization) == "intent_durable"
    authorization.settled = True
    authorization.finalization_outcome = "settled"
    assert gateway._current_disposition(authorization) == "already_finalized"
    authorization.finalization_outcome = "refunded"
    assert gateway._current_disposition(authorization) == "already_finalized"
    authorization.finalization_outcome = "reaped_snapshot"
    assert gateway._current_disposition(authorization) == "reaped_snapshot"


def test_literal_deferred_and_terminal_disposition_responses_match_router_helpers() -> None:
    _db, authorization = _seed()
    from trusted_router.storage_models import SettleOutboxRow

    intent = SettleOutboxRow(
        authorization_id=authorization.id, intent_kind="settle", settle_origin="typed",
        actual_cost_micro=120, model_id="model", selected_usage_type="Credits",
    )
    deferred = {"data": gateway._intent_durable_gateway_data(authorization, intent)}
    assert deferred == _json("settle_response_intent_durable.json")
    refund_intent = replace(intent, intent_kind="refund", actual_cost_micro=0)
    assert {"data": gateway._intent_durable_gateway_data(authorization, refund_intent)} == _json(
        "refund_response_intent_durable.json"
    )
    # A rolling/missing intent has no known cost, even though its disposition
    # remains durable. It must not masquerade as a zero-cost request.
    unknown = gateway._intent_durable_gateway_data(authorization)
    assert "cost_microdollars" not in unknown
    assert "cost" not in unknown

    authorization.settled = True
    authorization.finalization_outcome = "settled"
    authorization.finalized_cost_microdollars = 120
    authorization.finalized_generation_id = "gen-stage-d-fixture"
    authorization.finalized_usage_type = "Credits"
    authorization.finalized_model_id = "model"
    authorization.finalized_provider = "anthropic"
    authorization.finalized_region = "us"
    authorization.finalized_input_tokens = 100
    authorization.finalized_output_tokens = 10
    settled = {"data": gateway._already_settled_gateway_data(authorization)}
    assert settled == _json("settle_response_already_finalized.json")

    authorization.finalization_outcome = "refunded"
    authorization.finalized_cost_microdollars = 0
    refunded = {"data": gateway._already_settled_gateway_data(authorization)}
    assert refunded == _json("refund_response_already_finalized.json")

    authorization.finalization_outcome = "reaped_snapshot"
    authorization.finalized_cost_microdollars = 120
    reaped = {"data": gateway._already_settled_gateway_data(authorization)}
    assert reaped == _json("settle_response_reaped_snapshot.json")
    assert reaped == _json("refund_response_reaped_snapshot.json")
    assert reaped == _json("late_settle_after_reaped_snapshot_response.json")

    assert _json("settle_response_finalized.json")["data"]["disposition"] == "finalized"
    assert _json("refund_response_finalized.json")["data"]["disposition"] == "finalized"


def test_reaper_flag_defaults_off_and_rollout_pins_it_on() -> None:
    assert Settings(environment="test").reap_snapshot_booking_enabled is False
    rollout = (Path(__file__).parents[1] / "scripts" / "deploy" / "rollout.sh").read_text()
    assert '"TR_REAP_SNAPSHOT_BOOKING_ENABLED=true"' in rollout
    assert '"TR_REAP_SNAPSHOT_BOOKING_ENABLED=false"' not in rollout


@pytest.mark.parametrize("storage", ["typed", "payload_only", "mixed", "null", "partial"])
@pytest.mark.parametrize("use_snapshot", [True, False])
@pytest.mark.parametrize("microseconds", [0, 123456])
def test_finalize_preserves_heartbeat_committed_after_s1(
    storage: str, microseconds: int, use_snapshot: bool,
) -> None:
    # Independent list: dropping any one field from the SQL must fail this test.
    fields = ("heartbeat_seq", "heartbeat_at", "heartbeat_hash", "started_at",
              "selected_endpoint_id", "delivered_usage")
    store, db = make_fake_store(request_record_write_mode="typed")
    _db, initial = _seed(database=db)
    _seed_reaper_counters(db)
    snapshot = store.get_gateway_authorization(initial.id)  # S1
    assert snapshot is not None and snapshot.heartbeat_seq == 0
    started_at = NOW.replace(microsecond=microseconds)
    if storage != "null":
        assert _heartbeat(db, started_at=started_at).accepted  # commits before T3
    if storage == "partial":
        # A rolling row with only some heartbeat facts populated.
        row = db.gateway_authorizations[initial.id]
        payload = json.loads(row["payload"])
        for field in ("heartbeat_at", "heartbeat_hash", "delivered_usage"):
            row[field] = None
            payload.pop(field, None)
        row["payload"] = json.dumps(payload)
    current = store.get_gateway_authorization(initial.id)
    assert current is not None
    expected = {field: getattr(current, field) for field in fields}
    assert expected["heartbeat_seq"] == (0 if storage == "null" else 1)
    if storage in {"payload_only", "mixed"}:
        # Rolling revisions may have NULL typed columns. Their CURRENT
        # payload, not S1's payload, supplies those values to a strong read.
        row = db.gateway_authorizations[initial.id]
        payload = json.loads(row["payload"])
        for index, field in enumerate(fields):
            if storage == "payload_only" or index % 2 == 0:
                payload[field] = expected[field]
                row[field] = None
        row["payload"] = json.dumps(payload)
    generation = Generation(
        id="gen-heartbeat-race", request_id="req-heartbeat-race",
        gateway_request_id="trace-heartbeat-race", workspace_id="workspace",
        key_hash="key", model="model", provider_name="anthropic", app="",
        tokens_prompt=100, tokens_completion=10, total_cost_microdollars=100,
        usage_type=UsageType.CREDITS, speed_tokens_per_second=1,
        finish_reason="stop", status="success", streamed=True,
        created_at=NOW.isoformat(),
    )
    # The old finalize serialized the strong-read dataclass with json_body.
    # Freeze that serializer, and compute the oracle BEFORE running new SQL.
    expected_authorization = replace(current)
    expected_authorization.record_finalization(
        success=True, actual_microdollars=100,
        selected_usage_type=UsageType.CREDITS, generation=generation,
    )
    expected_payload = json.loads(parent_json_body(expected_authorization))
    result = store.typed_finalize_gateway_authorization_result(
        initial.id, success=True, actual_microdollars=100,
        selected_usage_type=UsageType.CREDITS, generation=generation,
        **({"authorization_snapshot": snapshot} if use_snapshot else {}),
    )
    assert result.finalized
    finalized_payload = json.loads(db.gateway_authorizations[initial.id]["payload"])
    assert finalized_payload.keys() == expected_payload.keys()
    assert finalized_payload == expected_payload
    assert db.gateway_authorizations[initial.id]["payload"] == parent_json_body(expected_authorization)
    with db.snapshot() as reader:
        direct = read_gateway_authorization(reader, _ParamTypes, initial.id)
    # Both strong merged store APIs (authorization and indexed evidence)
    # must expose the same facts as the raw payload and direct typed reader.
    reads = (direct, store.get_gateway_authorization(initial.id),
             store.get_gateway_authorization_by_gateway_request_id("trace-heartbeat-race"))
    for read in reads:
        assert read is not None
        assert {field: getattr(read, field) for field in fields} == expected
        assert read.settled and read.finalized_cost_microdollars == 100
    assert snapshot.heartbeat_seq == 0 and not snapshot.settled
    # Both entry paths must match the old contract, not each other's new merge.
    assert direct is not None
    assert asdict(direct) == asdict(expected_authorization)


def _sql_function_count(expression: str) -> int:
    # Ignore SQL string literals (paths and timestamp formats). Count all call
    # names, not a whitelist that could miss a newly introduced SQL function.
    unquoted = re.sub(r"'(?:[^']|'')*'", "''", expression)
    return len(re.findall(r"\b[A-Za-z_]\w*\s*\(", unquoted))


def test_finalize_payload_sql_function_budget() -> None:
    # Spanner rejects statements above 1000 functions. Leave headroom for the
    # rest of the UPDATE and future fields; the old 2**6 expansion fails here.
    assert _sql_function_count(request_records._SETTLED_PAYLOAD_SQL) <= 400


def test_finalize_payload_sql_growth_is_linear(monkeypatch: pytest.MonkeyPatch) -> None:
    fields = request_records._AUTHORIZATION_HEARTBEAT_FIELDS
    counts = []
    sizes = []
    for extra in range(7):
        monkeypatch.setattr(
            request_records, "_AUTHORIZATION_HEARTBEAT_FIELDS",
            fields + tuple(f"future_heartbeat_{index}" for index in range(extra)),
        )
        expression = request_records._settled_payload_sql()
        counts.append(_sql_function_count(expression))
        sizes.append(len(expression.encode()))
    assert counts[1] > counts[0]
    assert len({right - left for left, right in zip(counts[:-1], counts[1:], strict=True)}) == 1
    assert len({right - left for left, right in zip(sizes[:-1], sizes[1:], strict=True)}) == 1
    assert counts[-1] <= 400


@pytest.mark.parametrize("presence_mask", range(64))
@pytest.mark.parametrize("storage", ["typed", "payload_only", "mixed", "explicit_null"])
def test_finalize_payload_presence_matches_parent_serializer(
    presence_mask: int, storage: str,
) -> None:
    fields = ("heartbeat_seq", "heartbeat_at", "heartbeat_hash", "started_at",
              "selected_endpoint_id", "delivered_usage")
    db, initial = _seed()
    assert _heartbeat(db).accepted
    with db.snapshot() as reader:
        snapshot = read_gateway_authorization(reader, _ParamTypes, initial.id)
    assert snapshot is not None
    row = db.gateway_authorizations[initial.id]
    payload = json.loads(row["payload"])
    for index, field in enumerate(fields):
        payload.pop(field, None)
        if not presence_mask & (1 << index):
            row[field] = None
        elif storage == "explicit_null":
            payload[field] = None
            row[field] = None
        elif storage == "payload_only" or (storage == "mixed" and index % 2 == 0):
            payload[field] = getattr(snapshot, field)
            row[field] = None
        else:
            # Conflicting stale payload value must lose to the typed column.
            payload[field] = "stale"
    row["payload"] = json.dumps(payload)
    with db.snapshot() as reader:
        expected = read_gateway_authorization(reader, _ParamTypes, initial.id)
    assert expected is not None
    for authorization in (snapshot, expected):
        authorization.record_finalization(
            success=False, actual_microdollars=0,
            selected_usage_type=UsageType.CREDITS, generation=None,
        )
    expected_payload = json.loads(parent_json_body(expected))
    assert {field for field in fields if field in expected_payload} == {
        field for index, field in enumerate(fields)
        if storage != "explicit_null" and presence_mask & (1 << index)
    }
    assert db.run_in_transaction(
        lambda transaction: mark_gateway_authorization_settled(transaction, _ParamTypes, snapshot)
    ) == 1
    finalized_payload = json.loads(db.gateway_authorizations[initial.id]["payload"])
    assert finalized_payload.keys() == expected_payload.keys()
    assert finalized_payload == expected_payload
    assert db.gateway_authorizations[initial.id]["payload"] == parent_json_body(expected)


@pytest.mark.parametrize("field", [
    "heartbeat_seq", "heartbeat_at", "heartbeat_hash", "started_at",
    "selected_endpoint_id", "delivered_usage",
])
def test_finalize_omits_explicit_payload_json_null(field: str) -> None:
    db, authorization = _seed()
    row = db.gateway_authorizations[authorization.id]
    payload = json.loads(row["payload"])
    payload[field] = None
    row[field] = None
    row["payload"] = json.dumps(payload)
    with db.snapshot() as reader:
        reread = read_gateway_authorization(reader, _ParamTypes, authorization.id)
    assert reread is not None
    authorization = reread
    authorization.record_finalization(
        success=False, actual_microdollars=0,
        selected_usage_type=UsageType.CREDITS, generation=None,
    )
    expected_payload = json.loads(parent_json_body(authorization))
    assert field not in expected_payload
    assert db.run_in_transaction(
        lambda transaction: mark_gateway_authorization_settled(transaction, _ParamTypes, authorization)
    ) == 1
    finalized_payload = json.loads(db.gateway_authorizations[authorization.id]["payload"])
    assert finalized_payload.keys() == expected_payload.keys()
    assert finalized_payload == expected_payload
    assert db.gateway_authorizations[authorization.id]["payload"] == parent_json_body(authorization)


def _round4_payload_sql() -> str:
    # Frozen rejected construction: keep independent of the production builder.
    merged = "PARSE_JSON(@payload)"
    for column in ("heartbeat_seq", "heartbeat_at", "heartbeat_hash", "started_at",
                   "selected_endpoint_id", "delivered_usage"):
        value = column
        if column in {"started_at", "heartbeat_at"}:
            value = (
                f"FORMAT_TIMESTAMP(IF(MOD(UNIX_MICROS({column}),1000000)=0,"
                f"'%Y-%m-%dT%H:%M:%SZ','%Y-%m-%dT%H:%M:%E6SZ'),{column},'UTC')"
            )
        merged = (
            f"JSON_SET({merged},'$.{column}', IF({column} IS NULL,"
            f"JSON_QUERY(PARSE_JSON(payload),'$.{column}'),TO_JSON({value})),"
            f"create_if_missing=>{column} IS NOT NULL OR "
            f"JSON_QUERY(PARSE_JSON(payload),'$.{column}') IS NOT NULL)"
        )
    return f"TO_JSON_STRING({merged})"


def test_fake_rejects_round4_payload_sql(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(request_records, "_SETTLED_PAYLOAD_SQL", _round4_payload_sql())
    db, authorization = _seed()
    with pytest.raises(ValueError, match=(
        "INVALID_ARGUMENT: Argument 'create_if_missing' to JSON_SET "
        "must be a literal or query parameter"
    )):
        db.run_in_transaction(
            lambda transaction: mark_gateway_authorization_settled(
                transaction, _ParamTypes, authorization,
            )
        )


@pytest.mark.parametrize("expression,argument,function", [
    ("JSON_REMOVE(JSON_SET(x,'$.f',v), IF(col IS NULL, '$.f', NULL))", 2, "JSON_REMOVE"),
    ("JSON_SET(x, IF(col IS NULL, '$.f', '$.g'), v)", 2, "JSON_SET"),
    ("JSON_SET(x, '$.f', v, path_column, v)", 4, "JSON_SET"),
    ("JSON_SET(JSON_SET(x,'$.f',v,create_if_missing=>TRUE),path_column,v)", 2, "JSON_SET"),
    ("JSON_QUERY(x, IF(col IS NULL, '$.f', NULL))", 2, "JSON_QUERY"),
    ("JSON_STRIP_NULLS(x, IF(col IS NULL, '$.f', NULL))", 2, "JSON_STRIP_NULLS"),
])
@pytest.mark.parametrize("operation", ["select", "update"])
def test_fake_rejects_row_dependent_json_paths(
    expression: str, argument: int, function: str, operation: str,
) -> None:
    db = FakeSpannerDatabase()
    with pytest.raises(ValueError, match=(
        f"INVALID_ARGUMENT: Argument {argument} to {function} must be a constant expression"
    )):
        if operation == "select":
            with db.snapshot() as reader:
                reader.execute_sql(f"SELECT IF(FALSE, {expression}, NULL) FROM t")  # noqa: S608
        else:
            db.run_in_transaction(
                lambda transaction: transaction.execute_update(f"UPDATE t SET x={expression}")  # noqa: S608
            )


@pytest.mark.parametrize("option", ["TRUE", "FALSE", "NULL", "@create"])
def test_fake_accepts_literal_or_parameter_json_option(option: str) -> None:
    _validate_json_arguments(f"JSON_SET(x, '$.f', v, create_if_missing=>{option})")


@pytest.mark.parametrize("option", ["col IS NULL", "IF(col IS NULL, TRUE, FALSE)"])
def test_fake_rejects_row_dependent_json_option(option: str) -> None:
    with pytest.raises(ValueError, match="must be a literal or query parameter"):
        _validate_json_arguments(f"JSON_SET(x, '$.f', v, create_if_missing=>{option})")


@pytest.mark.parametrize("function,tail", [
    ("JSON_SET", ", v"), ("JSON_REMOVE", ""), ("JSON_QUERY", ""), ("JSON_STRIP_NULLS", ""),
])
def test_fake_accepts_constant_json_path(function: str, tail: str) -> None:
    _validate_json_arguments(f"{function}(x, IF(1=1, '$.f', NULL){tail})")


@pytest.mark.parametrize("expression,expected", [
    ("JSON_TYPE(JSON_QUERY(PARSE_JSON(@payload),'$.null_value'))", "null"),
    ("JSON_TYPE(JSON_QUERY(PARSE_JSON(@payload),'$.missing'))", None),
    ("COALESCE(JSON_TYPE(JSON_QUERY(PARSE_JSON(@payload),'$.missing')),'null')", "null"),
    ("TO_JSON_STRING(PARSE_JSON(@payload))", '{"a":"quote\\\"slash\\\\","null_value":null,"z":0}'),
    ("CONCAT(SUBSTR('abc',1,LENGTH('abc')-1),'}')", "ab}"),
    ("JSON_TYPE(TO_JSON(0))", "number"),
    ("JSON_TYPE(TO_JSON(FALSE))", "boolean"),
    ("JSON_TYPE(TO_JSON(''))", "string"),
    ("TO_JSON_STRING(JSON_QUERY(PARSE_JSON(@payload),IF(1=1,'$.z',NULL)))", "0"),
])
def test_fake_evaluates_settle_json_primitives(expression: str, expected: Any) -> None:
    payload = json.dumps({"z": 0, "null_value": None, "a": 'quote"slash\\'})
    assert _evaluate_authorization_json(expression, {}, {"payload": payload}) == expected


def test_fake_parse_json_rejects_invalid_json() -> None:
    with pytest.raises(json.JSONDecodeError):
        _evaluate_authorization_json("PARSE_JSON(@payload)", {}, {"payload": '{,"f":1}'})


@pytest.mark.parametrize("serialized", [
    "{}", "{ }", "[]", "null", ' {"id":"x"}', '{"id":"x"} ', '{,"f":1}',
    *[json.dumps({"id": "x", field: None}) for field in (
        "heartbeat_seq", "heartbeat_at", "heartbeat_hash", "started_at",
        "selected_endpoint_id", "delivered_usage",
    )],
])
def test_finalize_rejects_invalid_payload_parameter(
    serialized: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    db, authorization = _seed()
    original = request_records.json_body
    monkeypatch.setattr(
        request_records, "json_body",
        lambda value: serialized if isinstance(value, dict) else original(value),
    )
    before = db.transaction_execute_update_calls
    with pytest.raises(ValueError, match="nonempty JSON object without heartbeat keys"):
        db.run_in_transaction(
            lambda transaction: mark_gateway_authorization_settled(transaction, _ParamTypes, authorization)
        )
    assert db.transaction_execute_update_calls == before


def _pure_authorization(
    *,
    settled: bool = False,
    pricing_snapshot: str | None = None,
    cohort: bool = True,
    estimated_microdollars: int = 300,
    stage_d_prompt_tokens: int | None = 100,
    stage_d_max_output_tokens: int | None = 100,
    app_markup_basis_points: int = 0,
    receipt_fee_basis_points: int = 0,
    lease_mark: str | None = "settle,hb",
) -> GatewayAuthorization:
    return GatewayAuthorization(
        id="gwa-stage-d-pure",
        workspace_id="ws-made-up",
        key_hash="key-made-up",
        model_id="model",
        provider="anthropic",
        usage_type=UsageType.CREDITS,
        estimated_microdollars=estimated_microdollars,
        credit_reservation_id="reservation-made-up",
        settled=settled,
        pricing_snapshot=(
            (pricing_snapshot or _literal("pricing_document.json").decode().strip())
            if cohort
            else None
        ),
        heartbeat_seq=0 if cohort else None,
        stage_d_reason="ok" if cohort else "not_streaming",
        stage_d_prompt_tokens=stage_d_prompt_tokens,
        stage_d_max_output_tokens=stage_d_max_output_tokens,
        app_id="app-made-up" if app_markup_basis_points else "",
        app_markup_basis_points=app_markup_basis_points,
        app_owner_user_id="owner-made-up" if app_markup_basis_points else "",
        receipt_fee_basis_points=receipt_fee_basis_points,
        lease_mark=lease_mark,
    )


def test_evaluate_heartbeat_pure_accepts_and_prices_running_charge() -> None:
    authorization = _pure_authorization()
    result = evaluate_heartbeat_pure(
        authorization,
        selected_endpoint_id="anthropic/test",
        usage=_usage(input_tokens=100, output_tokens=10),
        stream=True,
    )
    assert result == HeartbeatResult(accepted=True, cap_micro=300, running_micro=120)

    # Frozen receipt fee and app markup are priced through the same layers as the row transaction.
    with_fees = _pure_authorization(app_markup_basis_points=1_250, receipt_fee_basis_points=1_200)
    base = endpoint_cost_microdollars_from_document(_json("pricing_document.json"), "anthropic/test", 100, 10)
    receipt = signed_receipt_price_microdollars(base, 1_200)
    expected = receipt + app_markup_microdollars(receipt, 1_250)
    fee_result = evaluate_heartbeat_pure(
        with_fees,
        selected_endpoint_id="anthropic/test",
        usage=_usage(input_tokens=100, output_tokens=10),
        stream=True,
    )
    assert fee_result == HeartbeatResult(accepted=True, cap_micro=300, running_micro=expected)


def test_evaluate_heartbeat_pure_prompt_overrun_allowance_and_output_bound() -> None:
    authorization = _pure_authorization()
    # A 400-token prompt with 10 output tokens runs to 420 microdollars, past the
    # 300 cap but within 300 plus the 300 prompt excess.
    overrun = evaluate_heartbeat_pure(
        authorization,
        selected_endpoint_id="anthropic/test",
        usage=_usage(input_tokens=400, output_tokens=10),
        stream=True,
    )
    assert overrun == HeartbeatResult(accepted=True, cap_micro=300, running_micro=420)

    # Exceeding the output token budget is still refused despite the prompt allowance.
    past_output = evaluate_heartbeat_pure(
        authorization,
        selected_endpoint_id="anthropic/test",
        usage=_usage(input_tokens=400, output_tokens=101),
        stream=True,
    )
    assert past_output == HeartbeatResult(accepted=False, reason="usage_exceeds_cap")


@pytest.mark.parametrize(
    ("label", "authorization", "endpoint_id", "usage", "stream", "expected_reason"),
    [
        (
            "settled_row",
            _pure_authorization(settled=True),
            "anthropic/test",
            _usage(),
            True,
            "already_terminal",
        ),
        (
            "non_stream",
            _pure_authorization(),
            "anthropic/test",
            _usage(),
            False,
            "out_of_cohort",
        ),
        (
            "missing_pricing_snapshot",
            _pure_authorization(cohort=False),
            "anthropic/test",
            _usage(),
            True,
            "out_of_cohort",
        ),
        (
            "token_overrun",
            _pure_authorization(),
            "anthropic/test",
            _usage(input_tokens=100, output_tokens=101),
            True,
            "usage_exceeds_cap",
        ),
        (
            "missing_token_limits",
            _pure_authorization(stage_d_max_output_tokens=None),
            "anthropic/test",
            _usage(),
            True,
            "usage_exceeds_cap",
        ),
        (
            "unknown_endpoint",
            _pure_authorization(),
            "anthropic/unpriced",
            _usage(),
            True,
            "endpoint_mismatch",
        ),
        (
            "charge_over_ceiling",
            _pure_authorization(estimated_microdollars=110),
            "anthropic/test",
            _usage(input_tokens=100, output_tokens=10),
            True,
            "usage_exceeds_cap",
        ),
    ],
    ids=lambda item: item if isinstance(item, str) else "",
)
def test_evaluate_heartbeat_pure_refusals(
    label: str,
    authorization: GatewayAuthorization,
    endpoint_id: str,
    usage: dict[str, int],
    stream: bool,
    expected_reason: str,
) -> None:
    result = evaluate_heartbeat_pure(
        authorization,
        selected_endpoint_id=endpoint_id,
        usage=usage,
        stream=stream,
    )
    assert result == HeartbeatResult(accepted=False, reason=expected_reason), label


def test_evaluate_heartbeat_pure_seq_wire_range() -> None:
    authorization = _pure_authorization()
    max_int64 = (1 << 63) - 1

    over = evaluate_heartbeat_pure(
        authorization,
        seq=max_int64 + 1,
        selected_endpoint_id="anthropic/test",
        usage=_usage(),
        stream=True,
    )
    assert over == HeartbeatResult(accepted=False, reason="endpoint_mismatch")

    zero = evaluate_heartbeat_pure(
        authorization,
        seq=0,
        selected_endpoint_id="anthropic/test",
        usage=_usage(),
        stream=True,
    )
    assert zero == HeartbeatResult(accepted=False, reason="endpoint_mismatch")

    largest = evaluate_heartbeat_pure(
        authorization,
        seq=max_int64,
        selected_endpoint_id="anthropic/test",
        usage=_usage(),
        stream=True,
    )
    assert largest == HeartbeatResult(accepted=True, cap_micro=300, running_micro=120)


def test_leased_not_streaming_refuses_heartbeat_in_pure_and_atomic() -> None:
    pure_auth = replace(_pure_authorization(), stage_d_reason=NOT_STREAMING_SNAPSHOT_REASON)
    assert pure_auth.pricing_snapshot is not None
    assert evaluate_heartbeat_pure(
        pure_auth,
        seq=1,
        selected_endpoint_id="anthropic/test",
        usage=_usage(),
        stream=True,
    ) == HeartbeatResult(accepted=False, reason="out_of_cohort")

    db, authorization = _seed()
    stored = db.gateway_authorizations[authorization.id]
    payload = json.loads(stored["payload"])
    payload["stage_d_reason"] = NOT_STREAMING_SNAPSHOT_REASON
    stored["payload"] = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    expires_before = db.reservations["reservation"]["expires_at"]

    result = _heartbeat(db)
    assert result == HeartbeatResult(accepted=False, reason="out_of_cohort")
    after = db.gateway_authorizations[authorization.id]
    assert after["heartbeat_seq"] == 0
    assert after["started_at"] is None
    assert db.reservations["reservation"]["expires_at"] == expires_before


def test_reaper_never_books_snapshot_for_leased_not_streaming_row() -> None:
    db, authorization = _seed(heartbeat_seq=1, delivered_usage=_usage())
    _seed_reaper_counters(db)
    stored = db.gateway_authorizations[authorization.id]
    payload = json.loads(stored["payload"])
    payload["stage_d_reason"] = NOT_STREAMING_SNAPSHOT_REASON
    stored["payload"] = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    stored["started_at"] = NOW

    result = reap_expired_reservations_result(
        db,
        _ParamTypes,
        now=NOW + timedelta(seconds=301),
        snapshot_booking_enabled=True,
    )
    assert (result.count, result.snapshot_bookings, result.refunded) == (1, 0, 1)
    assert result.out_of_cohort == 1
    assert db.reservations["reservation"]["actual_micro"] == 0
    assert db.typed[CREDIT_BALANCE_TABLE][("workspace", 0)]["total_usage"] == 0
    assert db.typed[KEY_LIMIT_TABLE][("key", 0)]["usage"] == 0
    after = db.gateway_authorizations[authorization.id]
    assert after["settled"] is True
    assert after["finalization_outcome"] == "refunded"
    assert after["finalized_cost_microdollars"] == 0
    assert db.generation_records == {}

    # A leased_not_streaming row with no heartbeat columns also expires uncharged.
    db_plain, auth_plain = _seed()
    _seed_reaper_counters(db_plain)
    plain_stored = db_plain.gateway_authorizations[auth_plain.id]
    plain_payload = json.loads(plain_stored["payload"])
    plain_payload["stage_d_reason"] = NOT_STREAMING_SNAPSHOT_REASON
    plain_stored["payload"] = json.dumps(plain_payload, sort_keys=True, separators=(",", ":"))
    plain_result = reap_expired_reservations_result(
        db_plain,
        _ParamTypes,
        now=NOW + timedelta(seconds=301),
        snapshot_booking_enabled=True,
    )
    assert (plain_result.count, plain_result.snapshot_bookings, plain_result.refunded) == (1, 0, 1)
    assert plain_result.out_of_cohort == 1
    plain_after = db_plain.gateway_authorizations[auth_plain.id]
    assert plain_after["settled"] is True
    assert plain_after["finalization_outcome"] == "refunded"
    assert plain_after["finalized_cost_microdollars"] == 0
    assert db_plain.generation_records == {}


def test_leased_messages_refuses_heartbeat_in_pure_and_atomic() -> None:
    pure_auth = replace(_pure_authorization(), stage_d_reason=MESSAGES_SNAPSHOT_REASON)
    assert pure_auth.pricing_snapshot is not None
    assert evaluate_heartbeat_pure(
        pure_auth,
        seq=1,
        selected_endpoint_id="anthropic/test",
        usage=_usage(),
        stream=True,
    ) == HeartbeatResult(accepted=False, reason="out_of_cohort")

    db, authorization = _seed()
    stored = db.gateway_authorizations[authorization.id]
    payload = json.loads(stored["payload"])
    payload["stage_d_reason"] = MESSAGES_SNAPSHOT_REASON
    stored["payload"] = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    expires_before = db.reservations["reservation"]["expires_at"]

    result = _heartbeat(db)
    assert result == HeartbeatResult(accepted=False, reason="out_of_cohort")
    after = db.gateway_authorizations[authorization.id]
    assert after["heartbeat_seq"] == 0
    assert after["started_at"] is None
    assert db.reservations["reservation"]["expires_at"] == expires_before


def test_reaper_never_books_snapshot_for_leased_messages_row() -> None:
    db, authorization = _seed(heartbeat_seq=1, delivered_usage=_usage())
    _seed_reaper_counters(db)
    stored = db.gateway_authorizations[authorization.id]
    payload = json.loads(stored["payload"])
    payload["stage_d_reason"] = MESSAGES_SNAPSHOT_REASON
    stored["payload"] = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    stored["started_at"] = NOW

    result = reap_expired_reservations_result(
        db,
        _ParamTypes,
        now=NOW + timedelta(seconds=301),
        snapshot_booking_enabled=True,
    )
    assert (result.count, result.snapshot_bookings, result.refunded) == (1, 0, 1)
    assert result.out_of_cohort == 1
    assert db.reservations["reservation"]["actual_micro"] == 0
    assert db.typed[CREDIT_BALANCE_TABLE][("workspace", 0)]["total_usage"] == 0
    assert db.typed[KEY_LIMIT_TABLE][("key", 0)]["usage"] == 0
    after = db.gateway_authorizations[authorization.id]
    assert after["settled"] is True
    assert after["finalization_outcome"] == "refunded"
    assert after["finalized_cost_microdollars"] == 0
    assert db.generation_records == {}

    # A leased_messages row with no heartbeat columns also expires uncharged.
    db_plain, auth_plain = _seed()
    _seed_reaper_counters(db_plain)
    plain_stored = db_plain.gateway_authorizations[auth_plain.id]
    plain_payload = json.loads(plain_stored["payload"])
    plain_payload["stage_d_reason"] = MESSAGES_SNAPSHOT_REASON
    plain_stored["payload"] = json.dumps(plain_payload, sort_keys=True, separators=(",", ":"))
    plain_result = reap_expired_reservations_result(
        db_plain,
        _ParamTypes,
        now=NOW + timedelta(seconds=301),
        snapshot_booking_enabled=True,
    )
    assert (plain_result.count, plain_result.snapshot_bookings, plain_result.refunded) == (1, 0, 1)
    assert plain_result.out_of_cohort == 1
    plain_after = db_plain.gateway_authorizations[auth_plain.id]
    assert plain_after["settled"] is True
    assert plain_after["finalization_outcome"] == "refunded"
    assert plain_after["finalized_cost_microdollars"] == 0
    assert db_plain.generation_records == {}
