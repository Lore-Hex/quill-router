"""Atomic typed-Spanner persistence for Stage D usage heartbeats."""

from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from trusted_router.app_markup_billing import app_markup_microdollars
from trusted_router.catalog import endpoint_provider_and_model
from trusted_router.pricing import signed_receipt_price_microdollars
from trusted_router.provider_contracts import provider_input_excludes_cache
from trusted_router.stage_d import (
    NOT_STREAMING_SNAPSHOT_REASON,
    billing_pricing_snapshot,
    endpoint_cost_microdollars_from_document,
    parse_pricing_snapshot,
)
from trusted_router.storage_gcp_io import run_in_transaction_with_retry
from trusted_router.storage_gcp_request_records import (
    AuthorizationDataError,
    read_gateway_authorization,
)

_INT64_MAX = (1 << 63) - 1

HeartbeatReason = Literal[
    "unknown_authorization",
    "already_terminal",
    "out_of_cohort",
    "stale_seq",
    "endpoint_mismatch",
    "usage_regression",
    "usage_exceeds_cap",
]


@dataclass(frozen=True, slots=True)
class HeartbeatResult:
    accepted: bool
    reason: HeartbeatReason | None = None
    seq: int | None = None
    expires_at_ms: int | None = None
    cap_micro: int | None = None
    running_micro: int | None = None
    replay: bool = False
    held_seq: int | None = None
    held_endpoint: str | None = None
    owner_rule: bool = False


class _RollbackHeartbeat(Exception):
    def __init__(self, result: HeartbeatResult) -> None:
        self.result = result


def evaluate_heartbeat_pure(
    authorization: Any,
    *,
    seq: int = 1,
    selected_endpoint_id: str,
    usage: dict[str, int],
    stream: bool,
) -> HeartbeatResult:
    """Pure non-DB heartbeat checks for a second-marked stream (section 5.2,
    step 12): settled state, cohort/stream eligibility, owner wire sequence
    range, token budget, pricing snapshot lookup, and running charge against
    the prompt-overrun ceiling."""
    if authorization.settled:
        return HeartbeatResult(accepted=False, reason="already_terminal")
    if (
        authorization.pricing_snapshot is None
        or authorization.stage_d_reason == NOT_STREAMING_SNAPSHOT_REASON
        or not stream
    ):
        return HeartbeatResult(accepted=False, reason="out_of_cohort")
    if type(seq) is not int or not 1 <= seq <= _INT64_MAX:
        return HeartbeatResult(accepted=False, reason="endpoint_mismatch")
    if _usage_exceeds_authorized_tokens(authorization, usage, selected_endpoint_id):
        return HeartbeatResult(accepted=False, reason="usage_exceeds_cap")
    document = parse_pricing_snapshot(authorization.pricing_snapshot)
    selected_provider = _selected_provider(authorization, selected_endpoint_id)
    try:
        running_micro = delivered_usage_charge_microdollars(
            authorization,
            document,
            selected_provider,
            selected_endpoint_id,
            usage,
        )
        ceiling_micro = stage_d_ceiling_microdollars(
            authorization,
            document,
            selected_provider,
            selected_endpoint_id,
            usage,
        )
    except ValueError:
        return HeartbeatResult(accepted=False, reason="endpoint_mismatch")
    cap_micro = _cap_micro(authorization)
    if running_micro > ceiling_micro:
        return HeartbeatResult(accepted=False, reason="usage_exceeds_cap")
    return HeartbeatResult(
        accepted=True,
        cap_micro=cap_micro,
        running_micro=running_micro,
    )


def heartbeat_gateway_atomic(
    database: Any,
    param_types: Any,
    *,
    authorization_id: str,
    seq: int,
    started_at: datetime,
    selected_endpoint_id: str,
    usage: dict[str, int],
    heartbeat_hash: str,
    stream: bool,
    grace_seconds: int,
    now: datetime | None = None,
) -> HeartbeatResult:
    """Read, validate, snapshot usage, and renew the hold in one transaction."""

    heartbeat_at = _utc(now or datetime.now(UTC))
    requested_renewal = heartbeat_at + timedelta(seconds=int(grace_seconds))
    delivered_usage = json.dumps(usage, sort_keys=True, separators=(",", ":"))

    def reject(
        reason: HeartbeatReason,
        *,
        held_seq: int | None = None,
        owner_rule: bool = False,
    ) -> HeartbeatResult:
        return HeartbeatResult(
            accepted=False,
            reason=reason,
            held_seq=held_seq,
            owner_rule=owner_rule,
        )

    def txn(transaction: Any) -> HeartbeatResult:
        authorization = read_gateway_authorization(
            transaction,
            param_types,
            authorization_id,
        )
        if authorization is None or authorization.credit_reservation_id is None:
            return reject("unknown_authorization")
        rows = list(
            transaction.execute_sql(
                "SELECT reservation_id, credit_reserved_micro, settled, expires_at "
                "FROM tr_reservation WHERE reservation_id=@rid",
                params={"rid": authorization.credit_reservation_id},
                param_types={"rid": param_types.STRING},
            )
        )
        if not rows:
            return reject("unknown_authorization")
        _reservation_id, _credit_reserved_micro, reservation_settled, expires_at = rows[0]
        if authorization.settled or bool(reservation_settled):
            return reject("already_terminal")
        if (
            authorization.pricing_snapshot is None
            or authorization.stage_d_reason == NOT_STREAMING_SNAPSHOT_REASON
            or not stream
        ):
            return reject("out_of_cohort")

        stored_seq = int(authorization.heartbeat_seq or 0)
        if seq < stored_seq:
            return reject("stale_seq", held_seq=stored_seq, owner_rule=True)
        if seq == stored_seq:
            if authorization.heartbeat_hash != heartbeat_hash:
                return reject("stale_seq", held_seq=stored_seq, owner_rule=True)
            if stored_seq == 0:
                return reject("stale_seq", held_seq=stored_seq, owner_rule=True)
            if (authorization.delivered_usage, authorization.selected_endpoint_id) != (
                    delivered_usage, selected_endpoint_id):
                # The hash is of both. What is forwarded is this heartbeat's, and its
                # charge must be of what the row kept.
                raise _unlike_its_heartbeat(authorization)
            document = parse_pricing_snapshot(authorization.pricing_snapshot)
            cap_micro = _cap_micro(authorization)
            return HeartbeatResult(
                accepted=True,
                seq=seq,
                expires_at_ms=_epoch_millis(expires_at),
                cap_micro=cap_micro,
                running_micro=delivered_usage_charge_microdollars(
                    authorization,
                    document,
                    _selected_provider(authorization, selected_endpoint_id),
                    selected_endpoint_id,
                    usage,
                ),
                replay=True,
                held_seq=stored_seq,
                held_endpoint=selected_endpoint_id,
            )

        # First, so that a row that cannot be read is a retry, which the gateway
        # makes while it has time to, and not an end.
        stored_usage = _kept_usage(authorization, stored_seq, usage)
        if seq > 1 and selected_endpoint_id != authorization.selected_endpoint_id:
            return reject("endpoint_mismatch", held_seq=stored_seq, owner_rule=True)
        if any(int(usage[name]) < stored_usage[name] for name in usage):
            return reject("usage_regression", held_seq=stored_seq, owner_rule=True)
        if _usage_exceeds_authorized_tokens(authorization, usage, selected_endpoint_id):
            return reject("usage_exceeds_cap", held_seq=stored_seq)

        document = parse_pricing_snapshot(authorization.pricing_snapshot)
        selected_provider = _selected_provider(authorization, selected_endpoint_id)
        try:
            running_micro = delivered_usage_charge_microdollars(
                authorization,
                document,
                selected_provider,
                selected_endpoint_id,
                usage,
            )
            # The cap bounds the output: a prompt above its estimate raises
            # it by that excess (stage_d_ceiling_microdollars).
            ceiling_micro = stage_d_ceiling_microdollars(
                authorization,
                document,
                selected_provider,
                selected_endpoint_id,
                usage,
            )
        except ValueError:
            return reject("endpoint_mismatch", held_seq=stored_seq)
        cap_micro = _cap_micro(authorization)
        if running_micro > ceiling_micro:
            return reject("usage_exceeds_cap", held_seq=stored_seq)
        confirm_open = False
        if stored_seq == 1 and authorization.started_at is None and seq > 1:
            from trusted_router.peanut_open import opening_hash
            from trusted_router.provider_contracts import LOCAL_GATEWAY_MODELS

            local = LOCAL_GATEWAY_MODELS.get(authorization.model_id)
            if (local and selected_endpoint_id == local[1] and authorization.fastpath_envelope is None
                    and selected_endpoint_identity(authorization, selected_endpoint_id)
                    == ("trustedrouter", authorization.model_id)):
                if authorization.heartbeat_hash != opening_hash(authorization, _epoch_millis(started_at)):
                    return reject("stale_seq", held_seq=stored_seq)
                confirm_open = True
        updated = transaction.execute_update(
            "UPDATE tr_gateway_authorization SET heartbeat_seq=@seq, "
            "heartbeat_at=@heartbeat_at, heartbeat_hash=@heartbeat_hash, "
            "delivered_usage=@delivered_usage, "
            "started_at=IF((@seq=1 OR @confirm_open) AND started_at IS NULL,@started_at,started_at), "
            "selected_endpoint_id=IF(@seq=1 AND selected_endpoint_id IS NULL,"
            "@selected_endpoint_id,selected_endpoint_id) "
            "WHERE authorization_id=@authorization_id AND settled=false "
            "AND COALESCE(heartbeat_seq,0)<@seq",
            params={
                "authorization_id": authorization_id,
                "seq": int(seq),
                "heartbeat_at": heartbeat_at,
                "heartbeat_hash": heartbeat_hash,
                "delivered_usage": delivered_usage,
                "started_at": _utc(started_at),
                "confirm_open": confirm_open,
                "selected_endpoint_id": selected_endpoint_id,
            },
            param_types={
                "authorization_id": param_types.STRING,
                "seq": param_types.INT64,
                "heartbeat_at": param_types.TIMESTAMP,
                "heartbeat_hash": param_types.STRING,
                "delivered_usage": param_types.STRING,
                "started_at": param_types.TIMESTAMP,
                "confirm_open": param_types.BOOL,
                "selected_endpoint_id": param_types.STRING,
            },
        )
        if int(updated) != 1:
            raise _RollbackHeartbeat(reject("stale_seq", held_seq=stored_seq))
        renewed = transaction.execute_update(
            "UPDATE tr_reservation SET expires_at=GREATEST(expires_at,@renewed_expires_at) "
            "WHERE reservation_id=@rid AND settled=false",
            params={
                "rid": authorization.credit_reservation_id,
                "renewed_expires_at": requested_renewal,
            },
            param_types={
                "rid": param_types.STRING,
                "renewed_expires_at": param_types.TIMESTAMP,
            },
        )
        if int(renewed) != 1:
            raise _RollbackHeartbeat(reject("already_terminal", held_seq=stored_seq))
        effective_expiry = max(_utc_datetime(expires_at), requested_renewal)
        return HeartbeatResult(
            accepted=True,
            seq=seq,
            expires_at_ms=_epoch_millis(effective_expiry),
            cap_micro=cap_micro,
            running_micro=running_micro,
            held_seq=stored_seq,
            held_endpoint=(
                selected_endpoint_id if authorization.selected_endpoint_id is None else authorization.selected_endpoint_id
            ),
        )

    try:
        return run_in_transaction_with_retry(
            database,
            txn,
            transaction_tag="tr_stage_d_heartbeat",
        )
    except _RollbackHeartbeat as rejected:
        return rejected.result


def _unlike_its_heartbeat(authorization: Any) -> AuthorizationDataError:
    broken = AuthorizationDataError("authorization's delivered usage is not as its heartbeat left it")
    broken.owner, broken.authorization_id = (authorization.workspace_id, authorization.key_hash), authorization.id
    return broken


def _kept_usage(authorization: Any, stored_seq: int, named: Iterable[str]) -> dict[str, int]:
    """What the row's last heartbeat delivered, by the counts that the next one
    names, each of which every heartbeat writes."""
    if stored_seq < 1:
        if authorization.delivered_usage is not None:
            raise _unlike_its_heartbeat(authorization)
        return dict.fromkeys(named, 0)
    try:
        kept = json.loads(authorization.delivered_usage)
        counts = {name: kept[name] for name in named}
    except (ValueError, TypeError, LookupError, RecursionError) as exc:
        raise _unlike_its_heartbeat(authorization) from exc
    if any(type(count) is not int or count < 0 for count in counts.values()):
        raise _unlike_its_heartbeat(authorization)
    return counts


def delivered_usage_counts(value: str | None) -> dict[str, int]:
    empty = {
        "input_tokens": 0,
        "output_tokens": 0,
        "cache_read_input_tokens": 0,
        "cache_creation_input_tokens": 0,
        "price_tier_input_tokens": 0,
        "reasoning_tokens": 0,
    }
    if value is None:
        return empty
    parsed = json.loads(value)
    return {name: int(parsed.get(name, 0)) for name in empty}


def normalized_delivered_prompt(
    provider: str, usage: dict[str, int], *, model_id: str | None = None
) -> tuple[int, int]:
    """(uncached input, total prompt) of a stream's delivered usage, by the
    settle path's own convention rule over the provider slug and the model id
    (provider_contracts.provider_input_excludes_cache; a caller passing the
    slug alone gets the slug's answer)."""
    reported = int(usage["input_tokens"])
    cached = int(usage["cache_read_input_tokens"])
    created = int(usage["cache_creation_input_tokens"])
    if cached or created:
        if provider_input_excludes_cache(provider, model_id):
            return reported, reported + cached + created
        return max(reported - cached - created, 0), reported
    return reported, reported


def delivered_usage_cost_microdollars(
    document: dict[str, Any],
    provider: str,
    endpoint_id: str,
    usage: dict[str, int],
    *,
    model_id: str | None = None,
) -> int:
    uncached, _total_prompt = normalized_delivered_prompt(provider, usage, model_id=model_id)
    return endpoint_cost_microdollars_from_document(
        document,
        endpoint_id,
        uncached,
        int(usage["output_tokens"]),
        cache_read_tokens=int(usage["cache_read_input_tokens"]),
        cache_creation_tokens=int(usage["cache_creation_input_tokens"]),
        price_tier_input_tokens=(int(usage["price_tier_input_tokens"]) or None),
    )


def delivered_usage_charge_microdollars(
    authorization: Any,
    document: dict[str, Any],
    provider: str,
    endpoint_id: str,
    usage: dict[str, int],
) -> int:
    """Price a heartbeat through the same frozen downstream fee layers as settle."""

    model_id = _selected_model_id(authorization, endpoint_id)
    billing_snapshot = billing_pricing_snapshot(authorization)
    if billing_snapshot is not None:
        # Only Fugu's pinned contract admits a private prompt-tier basis, just
        # as inline settlement and the gateway do. Preserve legacy cohorts.
        if provider != "sakana" or model_id != "sakana-ai/fugu-ultra-v1.1":
            usage = {**usage, "price_tier_input_tokens": 0}
        document = billing_snapshot
    charge = delivered_usage_cost_microdollars(
        document,
        provider,
        endpoint_id,
        usage,
        model_id=model_id,
    )
    receipt_fee_basis_points = int(authorization.receipt_fee_basis_points or 0)
    if receipt_fee_basis_points > 0:
        charge = signed_receipt_price_microdollars(
            charge,
            receipt_fee_basis_points,
        )
    app_markup_basis_points = int(authorization.app_markup_basis_points or 0)
    if app_markup_basis_points > 0:
        charge += app_markup_microdollars(charge, app_markup_basis_points)
    return charge


def _usage_exceeds_authorized_tokens(
    authorization: Any, usage: dict[str, int], selected_endpoint_id: str
) -> bool:
    prompt_limit = authorization.stage_d_prompt_tokens
    output_limit = authorization.stage_d_max_output_tokens
    if prompt_limit is None or output_limit is None:
        return True
    # The delivered prompt is read in the selected endpoint's convention, as
    # the running charge below reads it.
    _uncached, total_prompt = normalized_delivered_prompt(
        _selected_provider(authorization, selected_endpoint_id),
        usage,
        model_id=_selected_model_id(authorization, selected_endpoint_id),
    )
    # The prompt the provider reports is the prompt it took: the enclave's
    # estimate of it (chars/4 over the messages, no tools) is no bound on it,
    # and the stream cannot un-send it. A prompt above the estimate therefore
    # never spends the output budget; a prompt below it still lends the
    # difference to the output, as before (stage_d_ceiling_microdollars).
    authorized_prompt = min(total_prompt, int(prompt_limit))
    return authorized_prompt + int(usage["output_tokens"]) > int(prompt_limit) + int(output_limit)


def prompt_overrun_microdollars(
    authorization: Any,
    document: dict[str, Any],
    provider: str,
    endpoint_id: str,
    usage: dict[str, int],
) -> int:
    """What the delivered prompt costs above the authorized prompt estimate,
    priced on the selected endpoint through the same fee layers as the
    running charge: ``max(0, charge(delivered prompt) - charge(estimate))``.

    The estimate (``stage_d_prompt_tokens``, the enclave's
    ``estimated_input_tokens``) is chars/4 over the message contents. It
    counts no tool definitions, no provider-side tool-use system prompt and
    no tokenizer that splits finer than four characters a token, so on a
    tools-heavy Anthropic request the provider's prompt can exceed it by
    thousands of tokens. The cap prices the estimate plus the output budget,
    so without this allowance that excess spent the output budget before the
    first token, and a stream was cut with an empty reply that was billed
    anyway (2026-11-19 report). The provider has already taken that prompt;
    cutting the stream recovers none of it. The ceiling bounds the output.
    """
    prompt_limit = authorization.stage_d_prompt_tokens
    if prompt_limit is None:
        return 0
    delivered_prompt = {**usage, "output_tokens": 0, "reasoning_tokens": 0}
    authorized_prompt = {
        "input_tokens": int(prompt_limit),
        "output_tokens": 0,
        "cache_read_input_tokens": 0,
        "cache_creation_input_tokens": 0,
        "price_tier_input_tokens": 0,
        "reasoning_tokens": 0,
    }
    delivered = delivered_usage_charge_microdollars(
        authorization, document, provider, endpoint_id, delivered_prompt
    )
    authorized = delivered_usage_charge_microdollars(
        authorization, document, provider, endpoint_id, authorized_prompt
    )
    return max(0, delivered - authorized)


def stage_d_ceiling_microdollars(
    authorization: Any,
    document: dict[str, Any],
    provider: str,
    endpoint_id: str,
    usage: dict[str, int],
) -> int:
    """The running charge a heartbeat may reach: the cap (the
    authorization's estimate, ``_cap_micro``) plus the delivered prompt's
    overrun of the authorized prompt estimate
    (``prompt_overrun_microdollars``). The enclave's cut
    (quill-cloud-proxy ``stageDController.wouldExceedCapLocked``) applies the
    same allowance. Equivalently: the running charge with the prompt priced
    at no more than its estimate may not pass the cap, so the output keeps
    its whole budget whatever the prompt turned out to be."""
    return _cap_micro(authorization) + prompt_overrun_microdollars(
        authorization, document, provider, endpoint_id, usage
    )


def _cap_micro(authorization: Any) -> int:
    """The spend ceiling is the authorization's estimate, not the reservation.

    The reservation row's credit_reserved_micro is the credit hold: for a
    catalog route, a stream included, authorize prices it at no more than
    HOLD_OUTPUT_TOKENS of the output budget (authorize_candidates.
    hold_output_tokens). The estimate prices the whole budget, and it is what the gateway exports as
    cap_micro and cuts a stream at. Capping the running charge at the
    reservation would end a stream whose charge passed its credit hold,
    however many tokens that is.
    """
    return int(authorization.estimated_microdollars)


def selected_endpoint_identity(authorization: Any, endpoint_id: str | None) -> tuple[str, str]:
    """The (provider slug, router model id) a stream's delivered usage is
    billed in: the selected endpoint's, read from the catalog or, once the
    endpoint has left it, from the id's own shape
    (catalog.endpoint_provider_and_model);
    the authorization's own fields only for an id of neither kind. The
    selected endpoint may be a fallback candidate on another provider than
    the authorization names, so the authorization's fields are the last
    resort, not the first."""
    identity = endpoint_provider_and_model(endpoint_id)
    if identity is not None:
        return identity
    return str(authorization.provider), str(authorization.model_id)


def _selected_provider(authorization: Any, endpoint_id: str) -> str:
    return selected_endpoint_identity(authorization, endpoint_id)[0]


def _selected_model_id(authorization: Any, endpoint_id: str) -> str:
    return selected_endpoint_identity(authorization, endpoint_id)[1]


def _utc(value: datetime) -> datetime:
    return value.astimezone(UTC) if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _utc_datetime(value: Any) -> datetime:
    if isinstance(value, datetime):
        return _utc(value)
    if isinstance(value, str):
        return _utc(datetime.fromisoformat(value.replace("Z", "+00:00")))
    raise TypeError("reservation expiry is not a timestamp")


def _epoch_millis(value: Any) -> int:
    return int(_utc_datetime(value).timestamp() * 1000)
