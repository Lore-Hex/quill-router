from __future__ import annotations

import datetime as dt
import json
import logging
from contextvars import ContextVar
from dataclasses import dataclass, replace
from typing import Any, cast

from pydantic import ValidationError

from trusted_router.app_markup_billing import (
    APP_MARKUP_APP_ID_SETTLE_FIELD,
    APP_MARKUP_OWNER_SETTLE_FIELD,
    APP_MARKUP_PAYOUT_SETTLE_FIELD,
    app_markup_microdollars_from_charge,
    app_markup_owner_share_microdollars,
    app_markup_payout_event_id,
)
from trusted_router.async_settle_fence import frozen_apply
from trusted_router.catalog import PROVIDERS, endpoint_for_id
from trusted_router.catalog_data import PARASAIL_LIBERTY_2_0_MODEL_ID
from trusted_router.custom_model_billing import (
    USER_MODEL_ID_SETTLE_FIELD,
    USER_MODEL_OWNER_SETTLE_FIELD,
    USER_MODEL_PAYOUT_SETTLE_FIELD,
    user_model_payout_event_id,
)
from trusted_router.custom_model_markup_billing import (
    CUSTOM_MODEL_MARKUP_CHARGE_SETTLE_FIELD,
    CUSTOM_MODEL_MARKUP_ID_SETTLE_FIELD,
    CUSTOM_MODEL_MARKUP_OWNER_SETTLE_FIELD,
    CUSTOM_MODEL_MARKUP_PAYOUT_SETTLE_FIELD,
    custom_model_markup_owner_share_microdollars,
    custom_model_markup_payout_event_id,
)
from trusted_router.partner_billing import PARTNER_OPERATOR_COST_SETTLE_FIELD
from trusted_router.provider_contracts import provider_input_excludes_cache
from trusted_router.schemas import GatewaySettleRequest
from trusted_router.storage import STORE, Generation, typed_billing_store
from trusted_router.storage_errors import (
    LeasedAuthorizationSettled,
    ZeroReapAuthorizationSettled,
    ZeroReapIntentLeaseLost,
    ZeroReapIntentSuperseded,
    transient_store_error_types,
    uncertain_store_error_types,
)
from trusted_router.storage_gcp_authorize import SettleOutcome
from trusted_router.storage_gcp_codec import (
    generation_workspace_id as _generation_workspace_id,
)
from trusted_router.storage_gcp_codec import json_body as _json_body
from trusted_router.storage_gcp_settle_outbox import (
    SpannerSettleOutbox,
    frozen_intent_inputs,
)
from trusted_router.storage_models import (
    AppMarkupPayout,
    CustomModelMarkupPayout,
    GatewayAuthorization,
    SettleOutboxRow,
    UserModelPayout,
)
from trusted_router.types import SettleOrigin, UsageType

logger = logging.getLogger(__name__)

# Uncertain and retryable storage failures. Typed-origin rows PARK on
# `_UNCERTAIN_STORE_EXCS` (MF4/§6: a backend outage or ambiguous RPC outcome
# must not burn attempts toward dead); legacy-origin rows map to ERROR (drain
# backoff). Anything else propagates because an unrecognized exception or
# genuine application cancellation belongs to the caller's handler. The
# concrete exception classes are backend-specific, so `storage_errors` owns
# that mapping and this module stays free of cloud SDK imports:
# `_UNCERTAIN_STORE_EXCS` extends `transient_store_error_types()`
# (Aborted/DeadlineExceeded/InternalServerError/ResourceExhausted (session-pool
# and admission-control overload)/RetryError/ServiceUnavailable, plus the
# backend-neutral StoreConflict/StoreUnavailable) with SDK Unknown and SDK
# Cancelled. `_TRANSIENT_STORE_EXCS` has no production consumer here and is
# retained for existing StoreUnavailable subclass tests.
_TRANSIENT_STORE_EXCS = transient_store_error_types()
_UNCERTAIN_STORE_EXCS = uncertain_store_error_types()

# Carries a committed (TypedFinalizeResult, GatewayAuthorization) out of
# apply_frozen_settle when a synchronous caller records a zero-reap settle,
# without changing the @frozen_apply 1-argument signature.
ZERO_REAP_RECORDED: ContextVar[list[tuple[Any, GatewayAuthorization]] | None] = ContextVar(
    "zero_reap_recorded",
    default=None,
)
# Who applies the row, for the front door: the drain, unless a route does
# (async_settle_handler.finish). The apply takes the row alone.
SETTLE_ORIGIN: ContextVar[SettleOrigin] = ContextVar("settle_origin", default="drain")
#: Settlement kinds written by the regional-quota and spend-lease pilots
#: (removed 2026-09). Their escrow lived in a ledger that no longer exists, so
#: nothing can apply them; every such reservation had expired before this code
#: shipped. A surviving row is dead-lettered for operator review.
_RETIRED_SETTLEMENTS = frozenset({"regional_lease", "spend_lease"})

# Rolling legacy rows can still carry this historical marker (its literal text
# is persisted in outbox rows and must not change). New typed rows atomically
# enqueue ClickHouse delivery in the settlement transaction and never park.
_ACTIVITY_PARK_NOTE = "bigtable activity index pending"


class FrontDoorFailedOutcome(str):
    """PARK_LEASED_UNDECIDED carrying positive evidence that the fast-path
    front door answered `failed` to the terminal."""


class InvalidRowOutcome(str):
    """INVALID_ROW carrying the frozen inputs that failed validation."""

    failed_inputs: tuple[Any, ...]

    def __new__(cls, failed_inputs: tuple[Any, ...]) -> InvalidRowOutcome:
        value = super().__new__(cls, ApplyOutcome.INVALID_ROW)
        value.failed_inputs = failed_inputs
        return value


class LeaseRecordedOutcome(str):
    """PARK_LEASED_UNDECIDED carrying positive evidence that the fast-path
    front door answered `recorded` to the terminal: the fast path acknowledged
    it durably for the lease to decide (through the drain log, or the owner's
    own record acknowledged after its cutoff, or a peer path that appended),
    and the lease's auditor books the winning outcome in lease order; the
    submitted terminal's charge is not guaranteed to win (an earlier refund or
    reap can), and the outcome is decided by the lease rather than lost. The
    router's own outbox row, if one exists, resolves once the lease reports the
    outcome; a fresh synchronous attempt has no row yet (the gateway's retry
    resolves it or a later enqueue makes one)."""


class LeasedUndecidedExpiredOutcome(str):
    """ERROR from an aged leased intent undecided past the three-hour limit.

    Resolvers pass this outcome to mark() with the zero-reap guard, so a
    competing zero-reap refund that commits first is reconciled. A row that is
    still open stays pending and spends no attempt."""


class ApplyOutcome:
    SETTLED_NOW = "settled_now"
    ACTIVITY_PENDING = "activity_pending"
    ALREADY_SETTLED_WITH_CHARGE = "already_settled_with_charge"
    REAPED_SNAPSHOT = "reaped_snapshot"
    RESOLVED_ZERO_COST_ELSEWHERE = "resolved_zero_cost_elsewhere"
    # Legacy origin cannot disambiguate a charged replay from a refund/
    # failure-settle free release (legacy Reservation records no actual
    # amount). Increment 4: mark done; flag for low-priority review when a
    # sibling refund-intent outbox row exists for the same authorization_id.
    ALREADY_SETTLED_LEGACY = "already_settled_legacy"
    # §3 outcome table: settle intent => invariant violation (reaper won);
    # refund intent => benign replay of a free release.
    ALREADY_RELEASED_FREE = "already_released_free"
    RESERVATION_MISSING = "reservation_missing"
    # MF4: typed-origin rows park when typed storage is capability-missing or
    # transiently unavailable. Never reroute them to legacy after enqueue,
    # because settle_origin is frozen.
    PARK_TYPED_UNAVAILABLE = "park_typed_unavailable"
    # A leased intent the fast path has not decided yet (the lease's order
    # decides it, by the time the lease closes): parked, no attempt spent.
    PARK_LEASED_UNDECIDED = "park_leased_undecided"
    INVALID_ROW = "invalid_row"
    CANDIDATE_SUPERSEDED = "candidate_superseded"
    ERROR = "error"


# The fast path decides a terminal by the time its lease closes. After an
# owner crash that is the lease's expiry, the hold's longest life (2h20m) and
# the grace (fastpath/internal/service/service.go, Defaults), so three hours
# covers it. An intent undecided past that spends no attempt either, but it has
# another note, and its age counts from its creation.
_LEASED_UNDECIDED_MAX_AGE_SECONDS = 3 * 3600
# What a claim must have left, besides the front door's whole time, for a lease
# to be asked under it: for the record that is made in between, and for clocks
# that differ.
CLAIM_SPARE_SECONDS = 1.0


def normalized_prompt_accounting(
    provider_slug: str, body: GatewaySettleRequest, *, model_id: str | None = None
) -> tuple[int, int, int, int]:
    input_tokens = body.input_count
    cache_read = body.cache_read_count
    cache_creation = body.cache_creation_count
    # Provider-dependent prompt accounting: Anthropic-native usage reports
    # input_tokens EXCLUSIVE of cached tokens (input 14 + cache_read 6081 =
    # 6095-token prompt), while OpenAI-compatible and Gemini prompt counts
    # INCLUDE the cached subset. Normalize to (uncached, read, creation) for
    # pricing and store the TOTAL prompt on the generation for honest
    # dashboards. The rule is provider_contracts.provider_input_excludes_cache,
    # over the slug and the router model id (a reseller relaying Anthropic's
    # own usage for an anthropic/ model is exclusive too); a caller passing
    # the slug alone gets the slug's answer. The async billing snapshot's
    # prompt convention reads the same rule.
    if cache_read or cache_creation:
        if provider_input_excludes_cache(provider_slug, model_id):
            uncached_input = input_tokens
            total_input = input_tokens + cache_read + cache_creation
        else:
            # Cache reads and writes partition an inclusive prompt. Preserve
            # reads first and never charge a write for the same token.
            cache_read = min(input_tokens, cache_read)
            cache_creation = min(input_tokens - cache_read, cache_creation)
            uncached_input = max(input_tokens - cache_read - cache_creation, 0)
            total_input = input_tokens
    else:
        uncached_input = total_input = input_tokens
    return uncached_input, total_input, cache_read, cache_creation


@dataclass(frozen=True)
class _ParsedFrozenRow:
    body: GatewaySettleRequest
    body_dict: dict[str, Any]
    usage_type: UsageType


@dataclass(frozen=True)
class _ReconstructedFrozenSettle:
    usage_type: UsageType
    generation: Generation | None
    user_model_payout: UserModelPayout | None
    app_markup_payout: AppMarkupPayout | None
    custom_model_markup_payout: CustomModelMarkupPayout | None


def _parse_frozen_settle_row(row: SettleOutboxRow) -> _ParsedFrozenRow | None:
    if row.intent_kind not in {"settle", "refund"}:
        return None
    if row.selected_usage_type is None:
        return None
    if row.settle_origin not in {"typed", "legacy"}:
        return None
    parsed_body = _parse_settle_body(row.settle_body)
    if parsed_body is None:
        return None
    try:
        body = GatewaySettleRequest(**parsed_body)
    except ValidationError:
        return None
    if body.authorization_id != row.authorization_id:
        return None
    try:
        usage_type = UsageType.coerce(row.selected_usage_type)
    except (ValueError, TypeError):
        return None
    return _ParsedFrozenRow(
        body=body,
        body_dict=body.model_dump(exclude_none=True),
        usage_type=usage_type,
    )


def _reconstruct_frozen_settle(
    auth: GatewayAuthorization,
    row: SettleOutboxRow,
    *,
    parsed: _ParsedFrozenRow | None = None,
) -> _ReconstructedFrozenSettle | None:
    """Validate frozen payout/cost fields and rebuild the generation for a row."""
    if auth.id != row.authorization_id:
        return None
    resolved = parsed if parsed is not None else _parse_frozen_settle_row(row)
    if resolved is None:
        return None
    body_dict = dict(resolved.body_dict)
    operator_cost_raw = body_dict.pop(PARTNER_OPERATOR_COST_SETTLE_FIELD, None)
    payout_raw = body_dict.pop(USER_MODEL_PAYOUT_SETTLE_FIELD, None)
    owner_raw = body_dict.pop(USER_MODEL_OWNER_SETTLE_FIELD, None)
    model_raw = body_dict.pop(USER_MODEL_ID_SETTLE_FIELD, None)
    app_payout_raw = body_dict.pop(APP_MARKUP_PAYOUT_SETTLE_FIELD, None)
    app_owner_raw = body_dict.pop(APP_MARKUP_OWNER_SETTLE_FIELD, None)
    app_id_raw = body_dict.pop(APP_MARKUP_APP_ID_SETTLE_FIELD, None)
    custom_markup_raw = body_dict.pop(CUSTOM_MODEL_MARKUP_CHARGE_SETTLE_FIELD, None)
    custom_payout_raw = body_dict.pop(CUSTOM_MODEL_MARKUP_PAYOUT_SETTLE_FIELD, None)
    custom_owner_raw = body_dict.pop(CUSTOM_MODEL_MARKUP_OWNER_SETTLE_FIELD, None)
    custom_model_raw = body_dict.pop(CUSTOM_MODEL_MARKUP_ID_SETTLE_FIELD, None)
    provider_name_raw = body_dict.pop(PROVIDER_NAME_SETTLE_FIELD, None)
    success = row.intent_kind == "settle"
    try:
        # The body is read without its nulls, so an explicit null is an absent
        # name here, as it is for every frozen field above: the catalog's.
        if provider_name_raw is not None and (not isinstance(provider_name_raw, str) or not provider_name_raw):
            raise ValueError("invalid frozen provider name")
        operator_cost = (
            _operator_cost_microdollars(operator_cost_raw)
            if operator_cost_raw is not None
            else None
        )
        user_model_payout = _frozen_user_model_payout(
            auth,
            amount=payout_raw,
            owner_user_id=owner_raw,
            model_id=model_raw,
        )
        app_markup_payout = _frozen_app_markup_payout(
            auth,
            charge_microdollars=row.actual_cost_micro,
            amount=app_payout_raw,
            owner_user_id=app_owner_raw,
            app_id=app_id_raw,
        )
        custom_model_markup_payout, custom_model_markup_microdollars = (
            _frozen_custom_model_markup_payout(
                auth,
                charge_microdollars=row.actual_cost_micro,
                markup_microdollars=custom_markup_raw,
                amount=custom_payout_raw,
                owner_user_id=custom_owner_raw,
                model_id=custom_model_raw,
            )
        )
        generation = (
            _frozen_generation(
                auth,
                row,
                resolved.body,
                body_dict,
                resolved.usage_type,
                operator_cost_microdollars=operator_cost,
                app_markup_microdollars=app_markup_microdollars_from_charge(
                    row.actual_cost_micro, auth.app_markup_basis_points
                )
                if auth.app_markup_basis_points > 0
                else 0,
                custom_model_markup_microdollars=custom_model_markup_microdollars,
                frozen_provider_name=provider_name_raw,
            )
            if success
            else None
        )
    except (ValueError, TypeError):
        return None
    return _ReconstructedFrozenSettle(
        usage_type=resolved.usage_type,
        generation=generation,
        user_model_payout=user_model_payout,
        app_markup_payout=app_markup_payout,
        custom_model_markup_payout=custom_model_markup_payout,
    )


def frozen_generation_for_row(
    auth: GatewayAuthorization,
    row: SettleOutboxRow,
) -> Generation | None:
    """Rebuild and validate the frozen generation for a settle intent row."""
    if row.intent_kind != "settle":
        return None
    rebuilt = _reconstruct_frozen_settle(auth, row)
    return rebuilt.generation if rebuilt is not None else None


def _claim_ends_too_soon(row: SettleOutboxRow) -> bool:
    """Whether the claim may end before the front door has answered. A delivery that
    comes after its end can correct the charge, and the first charge that a lease
    records is the one that counts, so the old one must not be on its way then."""
    from trusted_router.config import get_settings

    if row.leased_until is None:
        return True
    left = dt.datetime.fromisoformat(row.leased_until.replace("Z", "+00:00")) - dt.datetime.now(dt.UTC)
    return left.total_seconds() < get_settings().fastpath_front_door_timeout_seconds + CLAIM_SPARE_SECONDS


def _superseded(row: SettleOutboxRow, *, held: bool = False) -> str | None:
    """What a claimed candidate is when the live intent's inputs or wire are others,
    or cannot be read; None when they are as the advisory scan before the claim read
    them. The claim keeps any refresh of them away. With `held`, it is superseded
    too once the claim is another's, or ends too soon to ask a lease under it, or the
    intent is finished with."""
    if row.lease_owner is None:
        return None
    database = getattr(STORE, "_database", None)
    param_types = getattr(STORE, "_param_types", None)
    if database is None or param_types is None:
        return None
    try:
        live = SpannerSettleOutbox(database, param_types).get(
            row.authorization_id,
            row.intent_kind,
        )
    except _UNCERTAIN_STORE_EXCS:
        if row.settle_origin == "typed":
            return ApplyOutcome.PARK_TYPED_UNAVAILABLE
        return ApplyOutcome.ERROR
    if held and (
        live is None
        or (live.status, live.lease_owner) != ("pending", row.lease_owner)
        or _claim_ends_too_soon(row)
    ):
        return ApplyOutcome.CANDIDATE_SUPERSEDED
    if (
        live is not None
        and live.status == "pending"
        and (live.workspace_id, live.async_version, *frozen_intent_inputs(live))
        != (row.workspace_id, row.async_version, *frozen_intent_inputs(row))
    ):
        return ApplyOutcome.CANDIDATE_SUPERSEDED
    return None


def _invalid_or_superseded(row: SettleOutboxRow) -> str:
    """Before dead-lettering a candidate that failed parsing or frozen-input
    validation, read the live intent's inputs; if they changed since the
    advisory candidate was read, treat it as superseded so the drain releases
    the claim instead of marking a valid replacement dead."""
    return _superseded(row) or InvalidRowOutcome(frozen_intent_inputs(row))


@frozen_apply
def apply_frozen_settle(row: SettleOutboxRow) -> str:
    """Apply one durable outbox row using only its frozen settle inputs.

    SF7: this dormant primitive is intentionally narrower than the HTTP settle
    handler. It must not import or call pricing, auto-refill, budget alert, or
    metadata broadcast code. A new typed settlement atomically writes the
    bounded generation record and ClickHouse delivery intent. Post-commit work
    is limited to loss-tolerant benchmark delivery; rolling legacy rows still
    use index_after_commit repair. Increment
    4's drain interprets the rich §3 outcome and decides row status/alerting.
    """
    parsed = _parse_frozen_settle_row(row)
    if parsed is None:
        return _invalid_or_superseded(row)

    success = row.intent_kind == "settle"
    try:
        auth = STORE.get_gateway_authorization(row.authorization_id)
    except _UNCERTAIN_STORE_EXCS:
        if row.settle_origin == "typed":
            return ApplyOutcome.PARK_TYPED_UNAVAILABLE
        return ApplyOutcome.ERROR
    if auth is None:
        return ApplyOutcome.RESERVATION_MISSING

    # Decision 70: a heartbeat snapshot is already the charged winner. Resolve
    # a late settle/refund intent before any generation indexing. That repair
    # step uses the late terminal payload and would overwrite the heartbeat
    # generation even though money is fixed.
    if auth.settled and auth.finalization_outcome == "reaped_snapshot":
        return ApplyOutcome.REAPED_SNAPSHOT
    # A marked row's lease is asked by what the intent says now, not by what it
    # said before it was claimed, and only by the worker that has it.
    if auth.lease_mark is not None and (stale := _superseded(row, held=True)) is not None:
        return stale

    # Do not short-circuit auth.settled here. The claim/finalize layer is the
    # authority; this pre-read is only for body construction and is TOCTOU-prone.
    try:
        rebuilt = _reconstruct_frozen_settle(auth, row, parsed=parsed)
    except OverflowError:  # a time that has no whole number of milliseconds
        if auth.lease_mark is None:
            raise
        # An older process left it: it waits for a person, and keeps its attempts.
        logger.error("settle intent makes no generation that can be kept authorization_id=%s", auth.id)
        return ApplyOutcome.PARK_TYPED_UNAVAILABLE
    if rebuilt is None or _not_let_in(auth, row):
        # MF3: deterministic-bad frozen rows dead-letter cleanly. Inline would
        # 500 at request time where the enclave retries; the drain must classify.
        return _invalid_or_superseded(row)
    usage_type = rebuilt.usage_type
    generation = rebuilt.generation
    user_model_payout = rebuilt.user_model_payout
    app_markup_payout = rebuilt.app_markup_payout
    custom_model_markup_payout = rebuilt.custom_model_markup_payout

    if row.settle_origin == "typed":
        outcome = _apply_typed(
            row,
            auth,
            success,
            usage_type,
            generation,
            user_model_payout,
            app_markup_payout,
            custom_model_markup_payout,
        )
    elif row.settle_origin == "legacy":
        outcome = _apply_legacy(
            row,
            success,
            usage_type,
            generation,
            user_model_payout,
            app_markup_payout,
            custom_model_markup_payout,
        )
    else:
        return ApplyOutcome.INVALID_ROW
    # The inline settle releases the user-model concurrency slot after it
    # finalizes; when the inline attempt died before that (this row exists
    # because it did), the repair is the only thing left that can. Releasing
    # is idempotent and independent of the money outcome, so do it for every
    # terminal-or-already-terminal result rather than leaving the model at
    # capacity until the slot's ttl.
    _release_user_model_slot_safely(auth)
    return outcome


def _not_let_in(auth: GatewayAuthorization, row: SettleOutboxRow) -> bool:
    """Whether a marked row's terminal, which an older process kept, is at what the
    row never let in: its records are made of the intent, at no cost too."""
    from trusted_router.services.fastpath_settle import let_in

    if auth.lease_mark is None or let_in(auth, row):
        return False
    logger.error("fastpath marked row's intent names what its row did not let in authorization_id=%s", auth.id)
    return True


def _release_user_model_slot_safely(auth: GatewayAuthorization) -> None:
    model_id = auth.user_provided_model_id
    if not model_id:
        return
    try:
        STORE.release_user_model_slot(model_id, auth.id)
    except Exception:
        logger.warning(
            "user_model_slot_release_failed authorization_id=%s model_id=%s",
            auth.id,
            model_id,
            exc_info=True,
        )


def _parse_settle_body(raw: str | None) -> dict[str, Any] | None:
    try:
        parsed = json.loads(raw) if raw is not None else None
    except (ValueError, RecursionError):  # also a number of more digits than Python reads
        return None
    return parsed if isinstance(parsed, dict) else None


# The provider's display name as the intent was enqueued, frozen into its
# settle body when the full record is on (Settings.fastpath_full_record), so a
# drain's retry after a provider is renamed makes the same generation and so
# the same record bytes. Never taken from a caller.
PROVIDER_NAME_SETTLE_FIELD = "_trustedrouter_provider_name"


def _frozen_provider(model_id: str | None, selected_endpoint_id: str | None) -> tuple[str, str]:
    provider_slug = (
        "parasail"
        if model_id == PARASAIL_LIBERTY_2_0_MODEL_ID
        else _provider_slug(selected_endpoint_id)
    )
    return provider_slug, PROVIDERS[provider_slug].name if provider_slug in PROVIDERS else provider_slug


# What a Spanner STRING(MAX) holds, in characters, and so an intent's settle_body.
SETTLE_BODY_MAX_CHARACTERS = 2_621_440


def settle_body_with_provider_name(
    frozen: dict[str, Any], *, authorization_id: str, model_id: str | None, selected_endpoint_id: str | None
) -> str:
    """An intent's settle body, with the display name that a drain of it would
    give its generation now in PROVIDER_NAME_SETTLE_FIELD. The name is for the
    record's sake alone, so where there is none to be had, or no room for it,
    the body goes without, as it does with the full record off."""
    try:
        name = _frozen_provider(model_id, selected_endpoint_id)[1]
    except Exception as failed:  # noqa: BLE001 - whatever it is, the settle goes on
        logger.error(
            "settle outbox provider name not frozen authorization_id=%s error=%s",
            authorization_id,
            type(failed).__name__,
        )
        name = ""
    if isinstance(name, str) and name:  # As the drain reads it (_frozen_generation).
        named = json.dumps({**frozen, PROVIDER_NAME_SETTLE_FIELD: name}, separators=(",", ":"))
        if len(named) <= SETTLE_BODY_MAX_CHARACTERS:
            return named
    return json.dumps(frozen, separators=(",", ":"))


def _frozen_generation(
    auth: GatewayAuthorization,
    row: SettleOutboxRow,
    body: GatewaySettleRequest,
    body_dict: dict[str, Any],
    usage_type: UsageType,
    *,
    operator_cost_microdollars: int | None = None,
    app_markup_microdollars: int = 0,
    custom_model_markup_microdollars: int = 0,
    frozen_provider_name: str | None = None,
) -> Generation:
    # MF5: rebuild generation metadata from the row's frozen decision and
    # settle_body only. Retired endpoints fall back to parsing the stored id;
    # pricing/catalog drift must not change the amount or provider attribution.
    provider_slug, provider_name = _frozen_provider(row.model_id, row.selected_endpoint_id)
    if frozen_provider_name is not None:
        provider_name = frozen_provider_name
    _uncached_input, total_input, _cache_read, _cache_creation = normalized_prompt_accounting(
        provider_slug, body, model_id=row.model_id
    )
    return Generation.from_settle_body(
        authorization=auth,
        provider_name=provider_name,
        model_id=row.model_id,
        usage_type=usage_type,
        provider=provider_slug,
        body=body_dict,
        input_tokens=total_input,
        output_tokens=body.output_count,
        actual_cost_microdollars=row.actual_cost_micro,
        app_markup_microdollars=app_markup_microdollars,
        custom_model_markup_microdollars=custom_model_markup_microdollars,
        operator_cost_microdollars=operator_cost_microdollars,
        rampart_byok_reference_microdollars=(
            _operator_cost_microdollars(body_dict.get("rampart_byok_reference_microdollars"))
            if auth.rampart_fee_basis_points and usage_type.is_byok() else None
        ),
    )


def _operator_cost_microdollars(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError("invalid frozen operator cost")
    return value


def _frozen_user_model_payout(
    auth: GatewayAuthorization,
    *,
    amount: Any,
    owner_user_id: Any,
    model_id: Any,
) -> UserModelPayout | None:
    fields = (amount, owner_user_id, model_id)
    if fields == (None, None, None):
        return None
    if isinstance(amount, bool) or not isinstance(amount, int) or amount < 0:
        raise ValueError("invalid frozen user-model payout")
    if not isinstance(owner_user_id, str) or not owner_user_id.strip():
        raise ValueError("invalid frozen user-model owner")
    if not isinstance(model_id, str) or not model_id.strip():
        raise ValueError("invalid frozen user-model id")
    if not auth.workspace_id:
        raise ValueError("invalid payout workspace")
    return UserModelPayout(
        owner_user_id=owner_user_id,
        model_id=model_id,
        amount_microdollars=amount,
        payer_workspace_id=auth.workspace_id,
    )


def _frozen_app_markup_payout(
    auth: GatewayAuthorization,
    *,
    charge_microdollars: int,
    amount: Any,
    owner_user_id: Any,
    app_id: Any,
) -> AppMarkupPayout | None:
    fields = (amount, owner_user_id, app_id)
    # The authorization is the source of truth for whether a payout exists and how much; the frozen body is a cross-check that can only reject, never create or suppress.
    if auth.app_markup_basis_points <= 0:
        if fields != (None, None, None):
            raise ValueError("authorization has no app markup")
        return None
    if not auth.workspace_id:
        raise ValueError("invalid payout workspace")
    if amount is not None and (
        isinstance(amount, bool) or not isinstance(amount, int) or amount < 0
    ):
        raise ValueError("invalid frozen app-markup payout")
    if owner_user_id is not None and (
        not isinstance(owner_user_id, str) or not owner_user_id.strip()
    ):
        raise ValueError("invalid frozen app-markup owner")
    if app_id is not None and (not isinstance(app_id, str) or not app_id.strip()):
        raise ValueError("invalid frozen app id")
    if owner_user_id is not None and owner_user_id != auth.app_owner_user_id:
        raise ValueError("frozen app-markup owner does not match authorization")
    if app_id is not None and app_id != auth.app_id:
        raise ValueError("frozen app id does not match authorization")
    markup = app_markup_microdollars_from_charge(
        charge_microdollars, auth.app_markup_basis_points
    )
    derived_amount = app_markup_owner_share_microdollars(markup)
    if amount is not None and amount != derived_amount:
        raise ValueError("frozen app-markup payout does not match derived amount")
    return AppMarkupPayout(
        auth.app_owner_user_id, auth.app_id, derived_amount, auth.workspace_id
    )


def _frozen_custom_model_markup_payout(
    auth: GatewayAuthorization,
    *,
    charge_microdollars: int,
    markup_microdollars: Any,
    amount: Any,
    owner_user_id: Any,
    model_id: Any,
) -> tuple[CustomModelMarkupPayout | None, int]:
    fields = (markup_microdollars, amount, owner_user_id, model_id)
    if auth.custom_model_markup_basis_points <= 0:
        if fields != (None, None, None, None):
            raise ValueError("authorization has no custom-model markup")
        return None, 0
    if (
        isinstance(markup_microdollars, bool)
        or not isinstance(markup_microdollars, int)
        or markup_microdollars < 0
        or markup_microdollars > charge_microdollars
    ):
        raise ValueError("invalid frozen custom-model markup")
    derived_amount = custom_model_markup_owner_share_microdollars(
        markup_microdollars
    )
    if isinstance(amount, bool) or not isinstance(amount, int) or amount != derived_amount:
        raise ValueError("invalid frozen custom-model payout")
    if owner_user_id != auth.custom_model_owner_user_id:
        raise ValueError("frozen custom-model owner does not match authorization")
    if model_id != auth.custom_model_id:
        raise ValueError("frozen custom-model id does not match authorization")
    if not isinstance(owner_user_id, str) or not owner_user_id.strip():
        raise ValueError("invalid frozen custom-model owner")
    if not isinstance(model_id, str) or not model_id.strip():
        raise ValueError("invalid frozen custom-model id")
    if not auth.workspace_id:
        raise ValueError("invalid payout workspace")
    return (
        CustomModelMarkupPayout(
            owner_user_id=owner_user_id,
            model_id=model_id,
            amount_microdollars=amount,
            payer_workspace_id=auth.workspace_id,
        ),
        markup_microdollars,
    )


def _provider_slug(endpoint_id: str | None) -> str:
    endpoint = endpoint_for_id(endpoint_id)
    if endpoint is not None:
        return endpoint.provider
    return _provider_slug_from_endpoint_id(endpoint_id)


def _provider_slug_from_endpoint_id(endpoint_id: str | None) -> str:
    if not endpoint_id or "@" not in endpoint_id:
        return "unknown"
    suffix = endpoint_id.rsplit("@", 1)[1]
    slug = suffix.split("/", 1)[0].strip()
    return slug or "unknown"


def _row_age_seconds(row: SettleOutboxRow) -> float | None:
    """How long ago the intent was enqueued; None for a row with no readable
    creation time, or one at the epoch, which is then treated as aged."""
    if not row.created_at:
        return None
    try:
        created = dt.datetime.fromisoformat(row.created_at.replace("Z", "+00:00"))
    except ValueError:
        return None
    if created.tzinfo is None:
        created = created.replace(tzinfo=dt.UTC)
    if created.timestamp() <= 0:
        return None
    return (dt.datetime.now(dt.UTC) - created).total_seconds()


def _apply_leased(
    row: SettleOutboxRow,
    auth: GatewayAuthorization,
    typed_store: Any,
    *,
    success: bool,
    usage_type: UsageType,
    generation: Generation | None,
) -> str:
    """The pilot's intent (docs/design/fast-admission-pilot.md): the terminal
    the route could not get decided is asked of the front door again, with
    the frozen charge; decided, its records are written and the row is the
    drain's to mark done; undecided, the row stays pending for a later
    pass. A marked row's settle that won has its records written by the
    lease's auditor (services/fastpath_marked.py), so the row of its refund, or
    a settle's that a process which reads no mark left, is done with nothing
    written here."""
    from trusted_router.config import get_settings
    from trusted_router.routes.internal.gateway import _fastpath_front_door
    from trusted_router.services import fastpath_settle, leased_wire

    if auth.settled:
        return _leased_ended_already(auth, success=success)
    # The first terminal that a lease records decides the charge, so an unmarked
    # row's is asked as a marked one's is (apply_frozen_settle).
    if auth.lease_mark is None and (stale := _superseded(row, held=True)) is not None:
        return stale
    charge = fastpath_settle.charge_for(success=success, actual_cost=row.actual_cost_micro, selected_usage_type=usage_type)
    settings = get_settings()
    marked = auth.lease_mark is not None
    try:
        decision = fastpath_settle.forward_terminal(
            _fastpath_front_door(settings),
            auth,
            success=success,
            charge=charge,
            generation=generation,
            full=(
                fastpath_settle.marked_record(auth, generation=generation, charge=charge)
                if success and marked
                else fastpath_settle.record_or_short(auth.id, lambda: fastpath_settle.full_record_v1(
                    auth, generation=generation, charge=charge, usage_type=usage_type))
                if success and settings.fastpath_full_record
                else None
            ),
            origin=SETTLE_ORIGIN.get(),
        )
        if marked and decision.success and decision.outcome is None:
            return ApplyOutcome.ALREADY_SETTLED_WITH_CHARGE
    except fastpath_settle.Undecided as undecided:
        if marked and isinstance(undecided, fastpath_settle.SettleWon):
            # As its row says once the auditor has written it (_leased_ended_already).
            return ApplyOutcome.ALREADY_SETTLED_WITH_CHARGE if undecided.charge else ApplyOutcome.ALREADY_RELEASED_FREE
        if isinstance(undecided, fastpath_settle.Unrecordable):
            # It waits for a person, however old it is, and keeps its attempts.
            return ApplyOutcome.PARK_TYPED_UNAVAILABLE
        age = _row_age_seconds(row)
        logger.warning(
            "settle outbox leased intent undecided authorization_id=%s intent_kind=%s why=%s age_seconds=%s",
            row.authorization_id,
            row.intent_kind,
            undecided,
            None if age is None else int(age),
        )
        if age is not None and age <= _LEASED_UNDECIDED_MAX_AGE_SECONDS:
            if undecided.frontdoor_failed:
                return FrontDoorFailedOutcome(ApplyOutcome.PARK_LEASED_UNDECIDED)
            if undecided.frontdoor_recorded:
                return LeaseRecordedOutcome(ApplyOutcome.PARK_LEASED_UNDECIDED)
            return ApplyOutcome.PARK_LEASED_UNDECIDED
        reconciled = _reconcile_zero_reap_after_leased_race(
            row,
            auth,
            typed_store,
            success=success,
            generation=generation,
            default_outcome=LeasedUndecidedExpiredOutcome(ApplyOutcome.ERROR),
        )
        assert reconciled is not None
        return reconciled
    try:
        result = typed_store.typed_finalize_leased_result(
            auth.id,
            success=decision.success,
            actual_microdollars=decision.charge,
            # A reap the lease decided records credits, whatever this terminal asked.
            selected_usage_type=(
                UsageType.CREDITS if decision.outcome is not None or decision.zero_reap else usage_type
            ),
            generation=decision.generation,
            authorization_snapshot=auth,
            mark_intent=None,
            # A claimed row is an unfinished intent, so retention waits for its
            # done-mark; a row with no claim may have no intent to mark.
            start_retention=row.lease_owner is None,
            outcome=decision.outcome,
            zero_reap=decision.zero_reap,
            reap_snapshot=decision.reap_snapshot,
        )
    except _UNCERTAIN_STORE_EXCS:
        # The store, not the row: parked, as the typed path parks it, with
        # no attempt spent.
        return ApplyOutcome.PARK_TYPED_UNAVAILABLE
    except ZeroReapAuthorizationSettled as race:
        if success:
            return _apply_zero_reap_settle(row, race.authorization, typed_store, generation)
        return ApplyOutcome.ALREADY_RELEASED_FREE
    except LeasedAuthorizationSettled as race:
        # Not the store's error, which parks a row for an hour and closes
        # async admission meanwhile.
        return _leased_ended_already(race.authorization, success=success)
    settle_zero_reap = decision.zero_reap and success
    if result is None or settle_zero_reap:
        reconciled = _reconcile_zero_reap_after_leased_race(
            row,
            auth,
            typed_store,
            success=success,
            generation=generation,
            default_outcome=(
                ApplyOutcome.PARK_TYPED_UNAVAILABLE
                if result is not None
                else ApplyOutcome.ALREADY_RELEASED_FREE
                if not success and decision.charge == 0
                else ApplyOutcome.ALREADY_SETTLED_WITH_CHARGE
            ),
        )
        assert reconciled is not None
        return reconciled
    if decision.outcome == fastpath_settle.REAPED_SNAPSHOT:
        return ApplyOutcome.REAPED_SNAPSHOT
    if decision.success != success:
        return ApplyOutcome.ALREADY_SETTLED_WITH_CHARGE
    if decision.zero_reap:
        return ApplyOutcome.ALREADY_RELEASED_FREE
    if decision.success and decision.outcome is None:
        # A settle's own row: a refund's told the settle won is undecided
        # above, and a reap has an outcome. The settle arrived when its
        # intent was written, whenever this pass writes its records.
        leased_wire.settled(
            auth, wire=leased_wire.WIRE_ASYNC if row.async_version is not None else leased_wire.WIRE_OLDER,
            settings=settings, arrived_at=row.created_at, closed=decision.closed,
        )
    if decision.charge != charge:
        # An earlier delivery of this settle won the lease, at its own price:
        # that is what was recorded, and this row's price was not recovered.
        return ApplyOutcome.ALREADY_SETTLED_WITH_CHARGE
    return ApplyOutcome.SETTLED_NOW


def _leased_ended_already(auth: GatewayAuthorization, *, success: bool) -> str:
    """A settled leased row's records are written, by the route or by the
    other kind's intent that won: this row is done, with nothing more to ask."""
    if auth.finalization_outcome == "reaped_snapshot":
        return ApplyOutcome.REAPED_SNAPSHOT
    if not success and int(auth.finalized_cost_microdollars or 0) == 0:
        return ApplyOutcome.ALREADY_RELEASED_FREE
    return ApplyOutcome.ALREADY_SETTLED_WITH_CHARGE


def _reconcile_zero_reap_after_leased_race(
    row: SettleOutboxRow,
    auth: GatewayAuthorization,
    typed_store: Any,
    *,
    success: bool,
    generation: Generation | None,
    default_outcome: str | None,
) -> str | None:
    """Reread after a leased finalize lost a race and record zero-reap settle if marked."""
    try:
        refreshed = STORE.get_gateway_authorization(auth.id)
    except _UNCERTAIN_STORE_EXCS:
        return ApplyOutcome.PARK_TYPED_UNAVAILABLE
    if refreshed is not None and refreshed.settled and refreshed.zero_reap_at is not None:
        if success:
            return _apply_zero_reap_settle(row, refreshed, typed_store, generation)
        return ApplyOutcome.ALREADY_RELEASED_FREE
    return default_outcome


def _apply_zero_reap_settle(
    row: SettleOutboxRow,
    auth: GatewayAuthorization,
    typed_store: Any,
    generation: Generation | None,
) -> str:
    """Record a delayed settle's zero-cost records on a zero-reaped row."""
    if auth.finalized_generation_id is not None:
        return ApplyOutcome.ALREADY_SETTLED_WITH_CHARGE
    if generation is None:
        return ApplyOutcome.INVALID_ROW
    record_zero_reap = getattr(typed_store, "typed_record_zero_reap_settle", None)
    if not callable(record_zero_reap):
        return ApplyOutcome.PARK_TYPED_UNAVAILABLE
    current_row = row
    current_generation = generation
    recorded: tuple[Any, GatewayAuthorization] | None = None
    for _ in range(2):
        mark_intent = current_row.intent_kind if current_row.lease_owner is None else None
        intent_payload_hash = (
            current_row.payload_hash if current_row.async_version == 1 else None
        )
        expected_lease_owner = current_row.lease_owner
        expected_intent_inputs = frozen_intent_inputs(current_row)
        try:
            recorded = record_zero_reap(
                auth.id,
                generation=current_generation,
                mark_intent=mark_intent,
                intent_payload_hash=intent_payload_hash,
                expected_lease_owner=expected_lease_owner,
                expected_intent_inputs=expected_intent_inputs,
            )
            break
        except ZeroReapIntentSuperseded as exc:
            refreshed_row = exc.intent
            refreshed_gen = frozen_generation_for_row(auth, refreshed_row)
            if refreshed_gen is None or _not_let_in(auth, refreshed_row):
                return _invalid_or_superseded(refreshed_row)
            current_row = (
                refreshed_row
                if row.lease_owner is not None
                else replace(refreshed_row, lease_owner=None, leased_until=None)
            )
            current_generation = refreshed_gen
        except ZeroReapIntentLeaseLost:
            return ApplyOutcome.PARK_TYPED_UNAVAILABLE
        except _UNCERTAIN_STORE_EXCS as exc:
            logger.warning(
                "zero-reap settle record ambiguous (%s); confirming authorization_id=%s",
                type(exc).__name__,
                auth.id,
            )
            break
    else:
        return ApplyOutcome.PARK_TYPED_UNAVAILABLE
    if recorded is not None:
        sink = ZERO_REAP_RECORDED.get()
        if sink is not None:
            sink.append(recorded)
        return ApplyOutcome.ALREADY_SETTLED_WITH_CHARGE
    try:
        winning = STORE.get_gateway_authorization(auth.id)
    except _UNCERTAIN_STORE_EXCS:
        return ApplyOutcome.PARK_TYPED_UNAVAILABLE
    if winning is not None and winning.settled and (
        winning.zero_reap_at is None or winning.finalized_generation_id is not None
    ):
        return ApplyOutcome.ALREADY_SETTLED_WITH_CHARGE
    return ApplyOutcome.PARK_TYPED_UNAVAILABLE


def _apply_typed(
    row: SettleOutboxRow,
    auth: GatewayAuthorization,
    success: bool,
    usage_type: UsageType,
    generation: Generation | None,
    user_model_payout: UserModelPayout | None,
    app_markup_payout: AppMarkupPayout | None,
    custom_model_markup_payout: CustomModelMarkupPayout | None,
) -> str:
    typed_store = typed_billing_store()
    if typed_store is None:
        # MF4: park typed-origin work until typed storage is available. Returning
        # here is read-only: no legacy reroute, no auth mark, no hold release.
        return ApplyOutcome.PARK_TYPED_UNAVAILABLE
    if auth.settled and auth.zero_reap_at is not None:
        if success:
            return _apply_zero_reap_settle(row, auth, typed_store, generation)
        return ApplyOutcome.ALREADY_RELEASED_FREE
    if auth.fastpath_envelope is not None:
        return _apply_leased(row, auth, typed_store, success=success, usage_type=usage_type, generation=generation)
    if auth.credit_reservation_id is None:
        return ApplyOutcome.RESERVATION_MISSING

    if auth.settlement in _RETIRED_SETTLEMENTS:
        logger.error(
            "settle_outbox.retired_settlement",
            extra={"authorization_id": auth.id, "settlement": auth.settlement},
        )
        return ApplyOutcome.INVALID_ROW

    generation_writes: list[tuple[str, str, str]] = []
    if success and generation is not None:
        generation_writes = [
            ("generation", generation.id, _json_body(generation)),
            (
                "generation_by_workspace",
                _generation_workspace_id(generation),
                _json_body({"generation_id": generation.id}),
            ),
        ]
    auth_settled = replace(auth)
    auth_settled.record_finalization(
        success=success,
        actual_microdollars=row.actual_cost_micro,
        selected_usage_type=usage_type,
        generation=generation,
    )
    try:
        result = typed_store.typed_finalize_gateway(
            reservation_id=auth.credit_reservation_id,
            authorization_id=auth.id,
            success=success,
            actual_micro=row.actual_cost_micro,
            settled_usage_type=str(usage_type),
            now=dt.datetime.now(dt.UTC),
            authorization=auth_settled,
            auth_body_settled=_json_body(auth_settled),
            generation_writes=generation_writes,
            generation=generation,
            user_model_payout=user_model_payout,
            app_markup_payout=app_markup_payout,
            custom_model_markup_payout=custom_model_markup_payout,
        )
    except _UNCERTAIN_STORE_EXCS:
        return ApplyOutcome.PARK_TYPED_UNAVAILABLE
    outcome = result.get("outcome")
    if outcome == SettleOutcome.SETTLED:
        # The typed transaction atomically persisted the bounded generation
        # record and operational analytics outbox row. Post-commit analytics
        # are loss-tolerant and cannot keep settlement work pending.
        if success and generation is not None:
            generation_store = cast(Any, typed_store).generation_store
            if result.get("activity_durable"):
                generation_store.post_commit_analytics(generation)
            elif not _index_generation_after_commit(typed_store, generation):
                return ApplyOutcome.ACTIVITY_PENDING
        return ApplyOutcome.SETTLED_NOW
    if outcome == SettleOutcome.NOT_FOUND:
        return ApplyOutcome.RESERVATION_MISSING
    if outcome == SettleOutcome.ERROR:
        return ApplyOutcome.ERROR
    if outcome == SettleOutcome.ALREADY_SETTLED:
        try:
            reservation = typed_store.read_typed_reservation(auth.credit_reservation_id)
        except _UNCERTAIN_STORE_EXCS:
            return ApplyOutcome.PARK_TYPED_UNAVAILABLE
        if reservation is None:
            return ApplyOutcome.RESERVATION_MISSING
        actual_micro = int(reservation.get("actual_micro") or 0)
        if (row.async_version == 1 or getattr(
                getattr(typed_store, "trust_settings", None), "async_settle_protection", False
        )) and not reservation.get("settled"):
            # The async fence can reject a NULL-version sibling while the
            # reservation is still open. A rejected claim is not a free release.
            return ApplyOutcome.PARK_TYPED_UNAVAILABLE
        if row.async_version == 1:
            from trusted_router.services.settle_outbox_drain import spanner_settle_outbox

            try:
                persisted = spanner_settle_outbox().get(row.authorization_id, row.intent_kind)
            except _UNCERTAIN_STORE_EXCS:
                return ApplyOutcome.PARK_TYPED_UNAVAILABLE
            if persisted is None:
                # A direct snapshot-bearing sync fallback owns no durable repair
                # intent. Its losing input cannot replace the winner's evidence.
                return (ApplyOutcome.ALREADY_SETTLED_WITH_CHARGE if actual_micro > 0
                        else ApplyOutcome.RESOLVED_ZERO_COST_ELSEWHERE)
            if persisted.payload_hash != row.payload_hash:
                return ApplyOutcome.INVALID_ROW
        if actual_micro > 0:
            # Refunds never carry a generation, so requiring one here made the
            # benign charged-settle-beats-refund replay unreachable and
            # dead-lettered it, pinning retention on a non-problem (issue #356).
            if not success:
                return ApplyOutcome.ALREADY_SETTLED_WITH_CHARGE
            if generation is None:
                return ApplyOutcome.INVALID_ROW
            if not _index_generation_after_commit(typed_store, generation):
                return ApplyOutcome.ACTIVITY_PENDING
            return ApplyOutcome.ALREADY_SETTLED_WITH_CHARGE
        if row.actual_cost_micro == 0:
            # Deliberately index every available generation, including a genuine
            # zero-cost reaper/refund race. This writes no billing state: the
            # reservation already returned ALREADY_SETTLED, so no credit or key
            # counter moves. It is not activity-ONLY though — index_after_commit
            # also records a provider benchmark and, when enabled, enqueues an
            # analytics-outbox event. Both are non-billing and at-least-once by
            # design with stable ids, so a replay overwrites rather than
            # duplicates. A park-note discriminator is unsound: inline settle,
            # a lost lease before park(), and operator re-arm can all leave a
            # repairable row without the note, causing silent destruction of its
            # only typed payload. An accurate $0 activity row is better evidence
            # than none; failure stays ACTIVITY_PENDING and preserves the body.
            # The activity write is idempotent, so replay cannot duplicate it.
            if generation is not None:
                if not _index_generation_after_commit(typed_store, generation):
                    return ApplyOutcome.ACTIVITY_PENDING
            return ApplyOutcome.RESOLVED_ZERO_COST_ELSEWHERE
        # Booked 0 while this row intended a real charge: the hold was resolved
        # WITHOUT our charge (reaper free-release, or a refund won the race).
        # For settle intent this is the §3 lost-charge signal; for refund intent
        # it is a benign replay — Increment 4 interprets outcome × intent_kind.
        return ApplyOutcome.ALREADY_RELEASED_FREE
    return ApplyOutcome.ERROR


def _apply_legacy(
    row: SettleOutboxRow,
    success: bool,
    usage_type: UsageType,
    generation: Generation | None,
    user_model_payout: UserModelPayout | None,
    app_markup_payout: AppMarkupPayout | None,
    custom_model_markup_payout: CustomModelMarkupPayout | None,
) -> str:
    try:
        finalized = STORE.finalize_gateway_authorization(
            row.authorization_id,
            success=success,
            actual_microdollars=row.actual_cost_micro,
            selected_usage_type=usage_type,
            generation=generation,
        )
    except ValueError:
        return ApplyOutcome.RESERVATION_MISSING
    except _UNCERTAIN_STORE_EXCS:
        return ApplyOutcome.ERROR
    if finalized:
        if success and user_model_payout is not None and user_model_payout.amount_microdollars > 0:
            try:
                STORE.credit_user_earnings(
                    user_model_payout.owner_user_id,
                    user_model_payout.amount_microdollars,
                    user_model_payout_event_id(row.authorization_id),
                    custom_model_id=user_model_payout.model_id,
                    payer_workspace_id=user_model_payout.payer_workspace_id,
                )
            except Exception:
                logger.error(
                    "user_model_payout_failed authorization_id=%s owner=%s",
                    row.authorization_id,
                    user_model_payout.owner_user_id,
                    exc_info=True,
                )
        if success and app_markup_payout is not None and app_markup_payout.amount_microdollars > 0:
            try:
                STORE.credit_user_earnings(
                    app_markup_payout.owner_user_id,
                    app_markup_payout.amount_microdollars,
                    app_markup_payout_event_id(row.authorization_id),
                    custom_model_id=app_markup_payout.app_id,
                    payer_workspace_id=app_markup_payout.payer_workspace_id,
                )
            except Exception:
                logger.error(
                    "app_markup_payout_failed authorization_id=%s owner=%s",
                    row.authorization_id,
                    app_markup_payout.owner_user_id,
                    exc_info=True,
                )
        if (
            success
            and custom_model_markup_payout is not None
            and custom_model_markup_payout.amount_microdollars > 0
        ):
            try:
                STORE.credit_user_earnings(
                    custom_model_markup_payout.owner_user_id,
                    custom_model_markup_payout.amount_microdollars,
                    custom_model_markup_payout_event_id(row.authorization_id),
                    custom_model_id=custom_model_markup_payout.model_id,
                    payer_workspace_id=(
                        custom_model_markup_payout.payer_workspace_id
                    ),
                )
            except Exception:
                logger.error(
                    "custom_model_markup_payout_failed authorization_id=%s owner=%s",
                    row.authorization_id,
                    custom_model_markup_payout.owner_user_id,
                    exc_info=True,
                )
        return ApplyOutcome.SETTLED_NOW
    if success and app_markup_payout is not None and app_markup_payout.amount_microdollars > 0:
        # Legacy settlement committed the customer charge separately from the
        # payout. Repair the latter on replay; the movement id makes this
        # exactly-once even if inline credit actually succeeded before dying.
        try:
            STORE.credit_user_earnings(
                app_markup_payout.owner_user_id,
                app_markup_payout.amount_microdollars,
                app_markup_payout_event_id(row.authorization_id),
                custom_model_id=app_markup_payout.app_id,
                payer_workspace_id=app_markup_payout.payer_workspace_id,
            )
        except Exception:
            logger.error(
                "app_markup_payout_repair_failed authorization_id=%s owner=%s",
                row.authorization_id,
                app_markup_payout.owner_user_id,
                exc_info=True,
            )
            return ApplyOutcome.ERROR
    if (
        success
        and custom_model_markup_payout is not None
        and custom_model_markup_payout.amount_microdollars > 0
    ):
        try:
            STORE.credit_user_earnings(
                custom_model_markup_payout.owner_user_id,
                custom_model_markup_payout.amount_microdollars,
                custom_model_markup_payout_event_id(row.authorization_id),
                custom_model_id=custom_model_markup_payout.model_id,
                payer_workspace_id=custom_model_markup_payout.payer_workspace_id,
            )
        except Exception:
            logger.error(
                "custom_model_markup_payout_repair_failed authorization_id=%s owner=%s",
                row.authorization_id,
                custom_model_markup_payout.owner_user_id,
                exc_info=True,
            )
            return ApplyOutcome.ERROR
    # Legacy free releases do exist (inline refund/failure-settle). Only the
    # typed origin can disambiguate via the reservation's actual_micro.
    return ApplyOutcome.ALREADY_SETTLED_LEGACY


def _index_generation_after_commit(
    typed_store: Any,
    generation: Generation,
) -> bool:
    generation_store = cast(Any, typed_store).generation_store
    return bool(generation_store.index_after_commit(generation))
