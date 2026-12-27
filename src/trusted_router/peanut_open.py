"""Sequence one for an attested, single-route local stream, in the reserve INSERT."""

import datetime as dt
import hashlib
import json
import re
from typing import Any

from trusted_router.provider_contracts import LOCAL_GATEWAY_MODELS
from trusted_router.schemas import GatewayHeartbeatRequest, GatewayHeartbeatUsage
from trusted_router.storage_models import GatewayAuthorization
from trusted_router.types import UsageType


def opening_hash(auth: GatewayAuthorization, started_ms: int) -> str:
    beat = _opening(auth, started_ms)
    canonical = json.dumps(beat.model_dump(exclude_none=True), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


def _opening(auth: GatewayAuthorization, started_ms: int) -> GatewayHeartbeatRequest:
    if not auth.endpoint_id or auth.endpoint_id != LOCAL_GATEWAY_MODELS[auth.model_id][1]:
        raise ValueError("Invalid local opening endpoint")
    return GatewayHeartbeatRequest(
        authorization_id=auth.id, seq=1, started_at_ms=started_ms,
        selected_endpoint_id=auth.endpoint_id,
        usage=GatewayHeartbeatUsage(input_tokens=auth.stage_d_prompt_tokens, output_tokens=0,
                                    cache_read_input_tokens=0, cache_creation_input_tokens=0,
                                    price_tier_input_tokens=0, reasoning_tokens=0),
        stream=True, elapsed_ms=0,
    )


def prepare_opening(auth: GatewayAuthorization, started_ms: int) -> None:
    from trusted_router.storage_gcp_stage_d import evaluate_heartbeat_pure

    # The authorization is new, not yet inserted. A declined offer leaves the
    # normal sequence-zero row and ordinary signed /heartbeat path untouched.
    now = dt.datetime.now(dt.UTC)
    local = LOCAL_GATEWAY_MODELS.get(auth.model_id)
    if (not auth.credit_reservation_id or auth.fastpath_envelope is not None
            or auth.heartbeat_seq != 0 or auth.stage_d_reason != "ok" or not auth.stage_d_boot_kid
            or local is None or auth.provider != "trustedrouter"
            or auth.endpoint_id != local[1] or auth.candidate_endpoint_ids != [local[1]]
            or auth.usage_type != UsageType.CREDITS or auth.estimated_microdollars <= 0
            or auth.additional_cost_reservation_microdollars or auth.receipt_fee_basis_points
            or auth.app_markup_basis_points or auth.rampart_fee_basis_points
            or not auth.stage_d_prompt_tokens or auth.custom_model_id or auth.user_provided_model_id
            or not re.fullmatch("[0-9a-f]{32}", auth.invocation_nonce or "")
            or abs(int(now.timestamp() * 1000) - started_ms) > 5000):
        return

    counts = _opening(auth, started_ms).usage.canonical_counts()
    result = evaluate_heartbeat_pure(auth, selected_endpoint_id=local[1], usage=counts, stream=True)
    if (not result.accepted or result.cap_micro != auth.estimated_microdollars
            or result.running_micro is None or not 0 <= result.running_micro <= auth.estimated_microdollars):
        return
    # The unacknowledged opening is NOT evidence of delivery. The reaper
    # refunds unstarted holds. Only a later signed heartbeat sets started_at;
    # successful short streams settle normally against exact final usage.
    auth.heartbeat_at = now.isoformat()
    auth.heartbeat_seq = 1
    auth.heartbeat_hash = opening_hash(auth, started_ms)
    auth.selected_endpoint_id = local[1]
    auth.delivered_usage = json.dumps(counts, sort_keys=True, separators=(",", ":"))


def acknowledge_opening(
    auth: GatewayAuthorization, started_ms: int, expires: dt.datetime, signed: bytes,
) -> dict[str, Any]:
    """Called only on a newly committed typed row, never on replay."""
    from trusted_router.storage_gcp_stage_d import evaluate_heartbeat_pure

    counts = _opening(auth, started_ms).usage.canonical_counts()
    endpoint = LOCAL_GATEWAY_MODELS[auth.model_id][1]
    result = evaluate_heartbeat_pure(auth, selected_endpoint_id=endpoint, usage=counts, stream=True)
    if (auth.selected_endpoint_id != endpoint or not result.accepted or auth.heartbeat_hash != opening_hash(auth, started_ms)
            or not auth.delivered_usage or json.loads(auth.delivered_usage) != counts):
        raise ValueError("Local opening does not match its reservation")
    return {
        "authorization_id": auth.id, "selected_endpoint_id": auth.selected_endpoint_id,
        "invocation_nonce": auth.invocation_nonce, "request_sha256": hashlib.sha256(signed).hexdigest(),
        "started_at_ms": started_ms, "usage": counts, "accepted": True, "seq": auth.heartbeat_seq,
        "cap_micro": result.cap_micro, "running_micro": result.running_micro,
        "expires_at_ms": int(expires.timestamp() * 1000),
    }
