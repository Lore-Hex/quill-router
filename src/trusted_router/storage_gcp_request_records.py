"""Typed Spanner storage for bounded gateway authorization state.

The generic ``tr_entities`` table is appropriate for low-volume control-plane
objects, but not for one row per inference request. Gateway authorizations are
active billing state until settle/refund wins the reservation claim. Once the
durable settle outbox confirms the index write, ``terminal_at`` starts a bounded
idempotency/audit window.

``terminal_at`` is deliberately nullable. Spanner TTL ignores NULL timestamps,
so an unresolved authorization or a settled request with pending metadata
repair can never be deleted by the row-deletion policy.

The JSON payload is the minimal content-free replay record needed to honor an
idempotency key after settlement. It expires with the typed row after 30 days.
Prompt and output content are never present in either representation.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import json
import re
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from pydantic import TypeAdapter, ValidationError

from trusted_router.client_context import parse_gateway_request_id
from trusted_router.partner_billing import NATIVE_BATCH_IDEMPOTENCY_PREFIX, partner_billing_mode
from trusted_router.stage_d import billing_pricing_snapshot, frozen_pricing_text
from trusted_router.storage_codec import fits_a_row
from trusted_router.storage_gcp_batch_dml import DmlStatement
from trusted_router.storage_gcp_codec import json_body
from trusted_router.storage_models import (
    AmbiguousGatewayRequestId,
    GatewayAuthorization,
    generation_id_for_authorization,
)
from trusted_router.types import UsageType

AUTHORIZATION_TABLE = "tr_gateway_authorization"

# Typed columns beside the JSON payload. The retired spend-lease pilot's
# columns (spend_lease_id, spend_lease_gen, spend_lease_allocated_micro,
# spend_lease_token, spend_lease_status, spend_lease_exp,
# spend_lease_admission_receipt, spend_lease_receipt_hash) stay in the schema,
# are NULL on every row written since the pilot's removal, and are neither
# written nor read here.
AUTHORIZATION_TYPED_COLUMNS = (
    "idempotency_fingerprint",
    "finalization_outcome",
    "finalized_cost_microdollars",
    "started_at",
    "heartbeat_seq",
    "heartbeat_at",
    "heartbeat_hash",
    "selected_endpoint_id",
    "delivered_usage",
    "pricing_snapshot",
    "stage_d_boot_kid",
    "invocation_nonce",
    "gateway_request_id",
)
# Additional typed columns read beside AUTHORIZATION_TYPED_COLUMNS. The first two
# are no part of the authorize INSERT: zero_reap_at is a commit-timestamp column
# that only zero-reap refund writers stamp, and finalized_generation_id is NULL
# at admission. lease_mark and lease_id are written with a leased row, and never
# after, but for an open row that the lease's backfill finds without its lease_id.
AUTHORIZATION_READ_ONLY_TYPED_COLUMNS = (
    "zero_reap_at",
    "finalized_generation_id",
    "lease_mark",
    "lease_id",
)
# The typed columns that whatever writes them writes into the payload too: an
# authorize, or the row's end. A heartbeat writes its columns alone.
_PAYLOAD_COLUMNS = (
    "idempotency_fingerprint", "pricing_snapshot", "stage_d_boot_kid", "invocation_nonce", "gateway_request_id",
    "finalization_outcome", "finalized_cost_microdollars", "lease_mark",
)
# The columns that are never in the payload.
_TYPED_ONLY_FIELDS = ("zero_reap_at", "lease_id")
AUTHORIZATION_READ_TYPED_COLUMNS = (
    *AUTHORIZATION_TYPED_COLUMNS,
    *AUTHORIZATION_READ_ONLY_TYPED_COLUMNS,
)
_TIMESTAMP_COLUMNS = ("started_at", "heartbeat_at")
_WHOLE_NUMBER_COLUMNS = ("heartbeat_seq", "finalized_cost_microdollars")
_REQUIRED_AUTHORIZATION_FIELDS: tuple[str, ...] = tuple(
    item.name
    for item in dataclasses.fields(GatewayAuthorization)
    if item.init
    and item.default is dataclasses.MISSING
    and item.default_factory is dataclasses.MISSING
)


class AuthorizationDataError(ValueError):
    """A persisted authorization value violates the typed-column contract."""

    # The workspace and the key hash by the row's columns, when a read of it
    # raised this: nobody else is to be told that there is such a row.
    owner: tuple[str, str] | None = None
    authorization_id: str | None = None


def authorization_typed_columns(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Map JSON payload facts to the authorization's typed columns, as long as each
    is something that its column holds."""
    values = {column: payload.get(column) for column in AUTHORIZATION_TYPED_COLUMNS}
    for column, value in values.items():
        if value is None:
            continue
        if column in _TIMESTAMP_COLUMNS:
            values[column] = _authorization_timestamp_from_payload(value)
        elif not (_holds_number(column, value) if column in _WHOLE_NUMBER_COLUMNS
                  else isinstance(value, str) and fits_a_row(value)):
            raise AuthorizationDataError(f"authorization {column} is nothing that its column holds")
    return values


def _holds_number(column: str, value: Any) -> bool:
    try:
        number = int(value)
    except (TypeError, ValueError, OverflowError):
        return False
    return fits_a_row(number) and (number >= 0 or column != "heartbeat_seq")


def authorization_typed_param_types(param_types: Any) -> dict[str, Any]:
    """Return the Spanner type map paired with :func:`authorization_typed_columns`."""
    return {
        "idempotency_fingerprint": param_types.STRING,
        "finalization_outcome": param_types.STRING,
        "finalized_cost_microdollars": param_types.INT64,
        "started_at": param_types.TIMESTAMP,
        "heartbeat_seq": param_types.INT64,
        "heartbeat_at": param_types.TIMESTAMP,
        "heartbeat_hash": param_types.STRING,
        "selected_endpoint_id": param_types.STRING,
        "delivered_usage": param_types.STRING,
        "pricing_snapshot": param_types.STRING,
        "stage_d_boot_kid": param_types.STRING,
        "invocation_nonce": param_types.STRING,
        "gateway_request_id": param_types.STRING,
    }


def merge_authorization_typed_columns(
    payload: Mapping[str, Any] | None,
    typed_columns: Mapping[str, Any],
) -> dict[str, Any]:
    """Merge mixed-revision authorization facts, one field at a time.

    A non-NULL typed value wins; a typed NULL falls back to the JSON payload.
    This preserves rows written payload-only by an older rolling revision.
    zero_reap_at, lease_mark and lease_id are never read from the payload: each
    comes only from its typed column, the last of a marked row alone.
    """
    merged = dict(payload or {})
    for column in (*_TYPED_ONLY_FIELDS, "lease_mark"):
        merged.pop(column, None)
    for column in (*AUTHORIZATION_TYPED_COLUMNS, "finalized_generation_id"):
        value = typed_columns.get(column)
        if value is None:
            continue
        merged[column] = _payload_timestamp(value) if column in _TIMESTAMP_COLUMNS else value
    zero_reap_at = typed_columns.get("zero_reap_at")
    if zero_reap_at is not None:
        merged["zero_reap_at"] = _payload_timestamp(zero_reap_at)
    if typed_columns.get("lease_mark") is not None:
        merged["lease_mark"], merged["lease_id"] = typed_columns["lease_mark"], typed_columns.get("lease_id")
    return merged


def _authorization_timestamp_from_payload(value: Any) -> datetime:
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError as exc:
            raise AuthorizationDataError("authorization timestamp must be ISO-8601") from exc
    else:
        raise AuthorizationDataError("authorization timestamp must be ISO-8601")
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def _payload_timestamp(value: Any) -> Any:
    if not isinstance(value, datetime):
        return value
    normalized = value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    return normalized.astimezone(UTC).isoformat().replace("+00:00", "Z")

# Importing GUARD_STATUSES would cycle because storage_gcp_settle_outbox imports
# the retention helpers below. Keep this SQL list in sync with that tuple.
_OUTBOX_GUARD_STATUS_SQL = "'pending', 'dead'"

_COMPLETE_GATEWAY_AUTHORIZATION_RETENTION_SQL = (
    "UPDATE tr_gateway_authorization SET terminal_at=@terminal_at "
    "WHERE authorization_id=@authorization_id AND settled=true "
    "AND terminal_at IS NULL"
)
_COMPLETE_GATEWAY_AUTHORIZATION_RETENTION_GUARDED_SQL = (
    "UPDATE tr_gateway_authorization SET terminal_at=@terminal_at "  # noqa: S608
    "WHERE authorization_id=@authorization_id AND settled=true "
    "AND terminal_at IS NULL "
    "AND NOT EXISTS (SELECT 1 FROM tr_settle_outbox o "
    "WHERE o.authorization_id = tr_gateway_authorization.authorization_id "
    f"AND o.status IN ({_OUTBOX_GUARD_STATUS_SQL}))"
)

_INSERT_GATEWAY_AUTHORIZATION_SQL = (
    "INSERT INTO tr_gateway_authorization ("
    "authorization_id, workspace_id, key_hash, reservation_id, model_id, "
    "provider, usage_type, estimated_microdollars, settled, created_at, "
    "terminal_at, payload, idempotency_fingerprint, finalization_outcome, "
    "finalized_cost_microdollars, started_at, heartbeat_seq, heartbeat_at, "
    "heartbeat_hash, selected_endpoint_id, delivered_usage, pricing_snapshot, "
    "stage_d_boot_kid, invocation_nonce, gateway_request_id"
    ") VALUES ("
    "@authorization_id, @workspace_id, @key_hash, @reservation_id, @model_id, "
    "@provider, @usage_type, @estimated_microdollars, false, @created_at, "
    "NULL, @payload, @idempotency_fingerprint, @finalization_outcome, "
    "@finalized_cost_microdollars, @started_at, @heartbeat_seq, @heartbeat_at, "
    "@heartbeat_hash, @selected_endpoint_id, @delivered_usage, @pricing_snapshot, "
    "@stage_d_boot_kid, @invocation_nonce, @gateway_request_id"
    ")"
)

_INSERT_GATEWAY_AUTHORIZATION_WITH_LEASE_SQL = (
    "INSERT INTO tr_gateway_authorization ("
    "authorization_id, workspace_id, key_hash, reservation_id, model_id, "
    "provider, usage_type, estimated_microdollars, settled, created_at, "
    "terminal_at, payload, idempotency_fingerprint, finalization_outcome, "
    "finalized_cost_microdollars, started_at, heartbeat_seq, heartbeat_at, "
    "heartbeat_hash, selected_endpoint_id, delivered_usage, pricing_snapshot, "
    "stage_d_boot_kid, invocation_nonce, gateway_request_id, lease_id, lease_mark"
    ") VALUES ("
    "@authorization_id, @workspace_id, @key_hash, @reservation_id, @model_id, "
    "@provider, @usage_type, @estimated_microdollars, false, @created_at, "
    "NULL, @payload, @idempotency_fingerprint, @finalization_outcome, "
    "@finalized_cost_microdollars, @started_at, @heartbeat_seq, @heartbeat_at, "
    "@heartbeat_hash, @selected_endpoint_id, @delivered_usage, @pricing_snapshot, "
    "@stage_d_boot_kid, @invocation_nonce, @gateway_request_id, @lease_id, @lease_mark"
    ")"
)

_SELECT_LEASE_ADMIT_GUARD_SQL = (
    "/* fastpath_lease_admit_check */ SELECT retire_at, admit_floor "
    "FROM tr_lease WHERE workspace_id=@workspace_id AND lease_id=@lease_id"
)

LEASE_ADMIT_MISSING = "lease_missing"
LEASE_ADMIT_RETIRED = "lease_retired"
LEASE_ADMIT_FLOOR = "lease_admit_floor"


def _timestamp_ns(value: Any) -> int:
    parsed = _authorization_timestamp_from_payload(value)
    to_pb = getattr(parsed, "timestamp_pb", None)
    if callable(to_pb):
        stamp = to_pb()
        return int(stamp.seconds) * 1_000_000_000 + int(stamp.nanos)
    delta = parsed - datetime(1970, 1, 1, tzinfo=UTC)
    return (delta.days * 86_400 + delta.seconds) * 1_000_000_000 + delta.microseconds * 1_000


def check_lease_admit_tx(
    transaction: Any,
    param_types: Any,
    *,
    workspace_id: str,
    lease_id: str,
    created_at: Any,
) -> str | None:
    """Read the lease row by key inside the admitting transaction.

    Returns None when the lease row exists, retire_at is NULL, and created_at
    is not before admit_floor when set; otherwise returns the refusal reason.
    """
    rows = list(
        transaction.execute_sql(
            _SELECT_LEASE_ADMIT_GUARD_SQL,
            params={"workspace_id": workspace_id, "lease_id": lease_id},
            param_types={
                "workspace_id": param_types.STRING,
                "lease_id": param_types.STRING,
            },
        )
    )
    if not rows:
        return LEASE_ADMIT_MISSING
    retire_at, admit_floor = rows[0]
    if retire_at is not None:
        return LEASE_ADMIT_RETIRED
    if admit_floor is not None and _timestamp_ns(created_at) < _timestamp_ns(admit_floor):
        return LEASE_ADMIT_FLOOR
    return None


def insert_gateway_authorization(
    transaction: Any,
    param_types: Any,
    authorization: GatewayAuthorization,
    *,
    created_at: Any,
    lease_id: str | None = None,
) -> None:
    sql, params, types = gateway_authorization_insert_statement(
        param_types, authorization, created_at=created_at, lease_id=lease_id,
    )
    transaction.execute_update(sql, params=params, param_types=types)


def _authorization_payload_json(
    authorization: GatewayAuthorization,
    *,
    exclude: tuple[str, ...] = (),
) -> str:
    """Serialize an authorization's JSON payload without its typed-only fields."""
    typed_only = (authorization.zero_reap_at, authorization.lease_id)
    if typed_only == (None, None) and not exclude:
        return json_body(authorization)
    payload = json.loads(json_body(authorization))
    for key in (*_TYPED_ONLY_FIELDS, *exclude):
        payload.pop(key, None)
    return json_body(payload)


def gateway_authorization_insert_statement(
    param_types: Any,
    authorization: GatewayAuthorization,
    *,
    created_at: Any,
    lease_id: str | None = None,
) -> DmlStatement:
    """Insert active authorization state in the caller's billing transaction."""
    typed = authorization_typed_columns(dataclasses.asdict(authorization))
    params: dict[str, Any] = {
        "authorization_id": authorization.id,
        "workspace_id": authorization.workspace_id,
        "key_hash": authorization.key_hash,
        "reservation_id": authorization.credit_reservation_id,
        "model_id": authorization.model_id,
        "provider": authorization.provider,
        "usage_type": str(authorization.usage_type),
        "estimated_microdollars": int(authorization.estimated_microdollars),
        "created_at": created_at,
        "payload": _authorization_payload_json(authorization),
        **typed,
    }
    types: dict[str, Any] = {
        "authorization_id": param_types.STRING,
        "workspace_id": param_types.STRING,
        "key_hash": param_types.STRING,
        "reservation_id": param_types.STRING,
        "model_id": param_types.STRING,
        "provider": param_types.STRING,
        "usage_type": param_types.STRING,
        "estimated_microdollars": param_types.INT64,
        "created_at": param_types.TIMESTAMP,
        "payload": param_types.STRING,
        **authorization_typed_param_types(param_types),
    }
    if lease_id is None:
        if authorization.lease_mark is not None:
            raise ValueError("an authorization with no lease id has no mark")
        return (_INSERT_GATEWAY_AUTHORIZATION_SQL, params, types)
    params["lease_id"], params["lease_mark"] = lease_id, authorization.lease_mark
    types["lease_id"] = types["lease_mark"] = param_types.STRING
    return (_INSERT_GATEWAY_AUTHORIZATION_WITH_LEASE_SQL, params, types)


# Built once: building one costs more than a read does.
_MARKED_PAYLOAD = TypeAdapter(GatewayAuthorization)
# An endpoint that a lease admits a request to, by its id: the model, the
# provider, and that the workspace's credit pays.
_PREPAID_ENDPOINT = re.compile(r"(.+)@[^@/]+/prepaid", re.DOTALL)


def _hold_marked_row(payload: Any, columns: Mapping[str, Any], typed: Mapping[str, Any]) -> None:
    """Refuse a marked row that is not as its authorize, or its end, writes one.
    The lease's auditor holds a settle's record, which is made of what is read
    here, to the row, and the lease has charged the settle by then
    (docs/design/fast-admission-terminals.md section 4.4). Every terminal goes
    by the envelope, and tells a row that has ended by what ended it. So each
    column is what the payload says; the payload has the members that a row
    has, each of its kind, and no others; and the row is open, or ended in one of
    the ways that there are (GatewayAuthorization.record_finalization)."""
    try:
        decoded = json.loads(payload, object_pairs_hook=_each_once)
        row = _MARKED_PAYLOAD.validate_json(payload, strict=True)
        wrong = _not_as_written(payload, decoded, row, columns, typed)
        if not wrong:
            return
    except ValidationError as exc:
        # The members alone: what they hold can be a customer's.
        wrong = sorted({str(each["loc"][0]) for each in exc.errors(include_url=False, include_input=False) if each["loc"]})
    except (ValueError, TypeError, RecursionError):
        wrong = []
    raise AuthorizationDataError(
        f"marked authorization is not as it was written: {', '.join(wrong) or 'payload'}")


def _each_once(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out = dict(pairs)
    if len(out) != len(pairs):
        raise ValueError("a member twice")
    return out


def _not_as_written(
    payload: str, decoded: dict[str, Any], row: GatewayAuthorization, columns: Mapping[str, Any], typed: Mapping[str, Any],
) -> list[str]:
    """The members of a marked row's payload that nothing which writes one writes so."""
    # A heartbeat writes its columns alone, which the row's end then writes here.
    beats = {name: _payload_timestamp(typed[name]) if row.settled else None for name in _AUTHORIZATION_HEARTBEAT_FIELDS}
    beats["heartbeat_seq"] = beats["heartbeat_seq"] or 0
    # Only the settle that comes after a zero reap writes its generation's column.
    reaped_at_nothing = typed["zero_reap_at"] is not None
    if typed["finalized_generation_id"] != (row.finalized_generation_id if reaped_at_nothing else None):
        return ["finalized_generation_id"]
    # The first heartbeat writes all of its columns, and none before it any.
    if any((typed[name] is not None) != bool(typed["heartbeat_seq"])
           for name in _AUTHORIZATION_HEARTBEAT_FIELDS if name != "heartbeat_seq"):
        return ["heartbeat_seq"]
    wrong = [name for name, value in {**columns, **beats}.items() if decoded.get(name) != value]
    written = _authorization_payload_json(row)
    again = json.loads(written)
    wrong += [name for name in sorted(decoded.keys() | again.keys())
              if name not in wrong and (name not in again or decoded.get(name) != again[name])]
    # Its authorize writes an open row's text, and Spanner that of one that has ended.
    if not wrong and not row.settled and payload != written:
        wrong.append("payload")
    if not row.fastpath_envelope:
        wrong.append("fastpath_envelope")
    if typed["lease_id"] is None:
        # Its lease is asked of it by this column.
        wrong.append("lease_id")
    if row.settlement != "local":
        wrong.append("settlement")
    if not _let_in_as_written(row):
        wrong.append("candidate_endpoint_ids")
    if not _ended_as_written(row, reaped_at_nothing):
        wrong.append("finalization_outcome")
    return wrong or not_admitted_so(row)


def not_admitted_so(row: GatewayAuthorization) -> list[str]:
    """The members of a row that no request which is marked was admitted with, since
    one with any is not marked (fastpath_marks.lease_mark). A settle goes by them to how it is billed, where one
    that is billed otherwise can be refused for good, and the auditor holds a record to
    them (holdAdmission and holdCandidates in
    fastpath/internal/auditor/compare_record.go)."""
    prices = billing_pricing_snapshot(row)
    prompt, output = row.stage_d_prompt_tokens, row.stage_d_max_output_tokens
    try:
        partners = partner_billing_mode(
            requested_model_id=row.requested_model_id, route_type=None, idempotency_key=row.idempotency_key) is not None
    except ValueError:
        partners = True
    held = {
        "pricing_snapshot": row.stage_d_reason == "ok" and prices is not None
        and frozen_pricing_text(prices) == row.pricing_snapshot,
        "stage_d_prompt_tokens": prompt is not None and prompt >= 0,
        "stage_d_max_output_tokens": output is not None and output > 0,
        "gateway_request_id": row.gateway_request_id is None
        or parse_gateway_request_id(row.gateway_request_id) is not None,
        "stage_d_boot_kid": bool(row.stage_d_boot_kid),
        "fastpath_end_of_life": _is_end_of_life(row.fastpath_end_of_life or ""),
        "idempotency_key": not partners and not (row.idempotency_key or "").startswith(NATIVE_BATCH_IDEMPOTENCY_PREFIX),
        # Beside what billing_pricing_snapshot takes no row with (admittedAtNone).
        "key_reserved_microdollars": not row.key_reserved_microdollars,
        "rampart_fee_basis_points": not row.rampart_fee_basis_points,
        "a value": fits_a_row(vars(row)),
    }
    return [name for name, holds in held.items() if not holds]


_END_OF_LIFE = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d{6})?(Z|[+-]\d\d:\d\d)", re.ASCII)


def _is_end_of_life(text: str) -> bool:
    """Whether it is a time as both that admit a request write one (endsAt)."""
    try:
        return _END_OF_LIFE.fullmatch(text) is not None and (
            dt.datetime.fromisoformat(text.replace("Z", "+00:00")).isoformat().replace("+00:00", "Z") == text)
    except ValueError:
        return False


def _let_in_as_written(row: GatewayAuthorization) -> bool:
    """Whether the endpoints that a row let in are those it froze prices for, each
    with its model, and the first is its own. What a settle names is held to them
    (fastpath_settle.let_in), and one that names another is refused for good."""
    endpoints = row.candidate_endpoint_ids
    served = [_PREPAID_ENDPOINT.fullmatch(endpoint) for endpoint in endpoints]
    try:
        priced = [each["endpoint_id"] for each in json.loads(row.pricing_snapshot or "")["candidates"]]
    except (ValueError, TypeError, KeyError, RecursionError):
        return False
    return (
        endpoints[:1] == [row.endpoint_id] == [f"{row.model_id}@{row.provider}/prepaid"]
        and row.candidate_model_ids[:1] == [row.model_id] and priced == endpoints and [each and each[1] for each in served] == row.candidate_model_ids)


def let_in_at(row: GatewayAuthorization, model: str | None, provider: str | None) -> bool:
    """Whether a row let in a model's endpoint at a provider. The endpoint alone does
    not tell the two apart, as a model's name can have an @."""
    return any(pair == (f"{model}@{provider}/prepaid", model)
               for pair in zip(row.candidate_endpoint_ids, row.candidate_model_ids, strict=False))


def _ended_as_written(row: GatewayAuthorization, reaped_at_nothing: bool) -> bool:
    """Whether a marked row is open, or ended as one of the writes of its end
    leaves it: settled, or reaped at a heartbeat, with a generation, or refunded
    at no cost and with none, unless a zero reap's settle came after it. Each
    of them makes the generation's id of the row's own."""
    outcome, cost, generation = row.finalization_outcome, row.finalized_cost_microdollars, row.finalized_generation_id
    by = (row.finalized_model_id, row.finalized_provider)
    tokens = (row.finalized_input_tokens, row.finalized_output_tokens, row.finalized_reasoning_tokens,
              row.finalized_cached_input_tokens)
    if not row.settled:
        return not reaped_at_nothing and (
            outcome, cost, generation, row.finalized_usage_type, row.finalized_region, *by, *tokens) == (None,) * 11
    if cost is None or cost < 0 or row.finalized_usage_type != UsageType.CREDITS or row.finalized_region != row.region:
        return False
    if generation is None:
        return outcome == "refunded" and cost == 0 and (*by, *tokens) == (row.model_id, row.provider, 0, 0, 0, 0)
    if generation != generation_id_for_authorization(row.id) or not let_in_at(row, *by) or any(
            count is None or count < 0 for count in tokens):
        return False
    if reaped_at_nothing:
        return outcome == "refunded" and cost == 0
    return outcome in {"settled", "reaped_snapshot"}


def read_gateway_authorization(
    reader: Any,
    param_types: Any,
    authorization_id: str,
    *,
    require_reservation_match: bool = False,
) -> GatewayAuthorization | None:
    rows = list(
        reader.execute_sql(
            "SELECT authorization_id, workspace_id, key_hash, reservation_id, "
            "model_id, provider, usage_type, estimated_microdollars, settled, "
            "created_at, payload, idempotency_fingerprint, finalization_outcome, "
            "finalized_cost_microdollars, started_at, heartbeat_seq, heartbeat_at, "
            "heartbeat_hash, selected_endpoint_id, delivered_usage, pricing_snapshot, "
            "stage_d_boot_kid, invocation_nonce, gateway_request_id, "
            "zero_reap_at, finalized_generation_id, lease_mark, lease_id "
            "FROM tr_gateway_authorization "
            "WHERE authorization_id=@authorization_id",
            params={"authorization_id": authorization_id},
            param_types={"authorization_id": param_types.STRING},
        )
    )
    if not rows:
        return None
    try:
        return _authorization_of(rows[0], require_reservation_match=require_reservation_match)
    except AuthorizationDataError as broken:
        broken.owner, broken.authorization_id = (str(rows[0][1]), str(rows[0][2])), authorization_id
        raise


def _payload_members(payload: Any) -> Mapping[str, Any]:
    """A row's payload, with every member that a row has to have. One that has not
    cannot be read, and its reader is told whose it is."""
    try:
        decoded = json.loads(payload)
    except (TypeError, ValueError, RecursionError) as exc:
        raise AuthorizationDataError("authorization payload unreadable") from exc
    if not isinstance(decoded, Mapping):
        raise AuthorizationDataError("authorization payload must be a JSON object")
    missing = [field for field in _REQUIRED_AUTHORIZATION_FIELDS if field not in decoded]
    if missing:
        raise AuthorizationDataError(f"authorization payload missing required fields: {', '.join(missing)}")
    return decoded


def _merged(payload: Mapping[str, Any] | None, typed: Mapping[str, Any]) -> dict[str, Any]:
    """The row's facts of both its places, as long as they are some that a row can be
    written with: one that could never be ended is not read either, and no lease is
    asked for it."""
    merged = merge_authorization_typed_columns(payload, typed)
    authorization_typed_columns(merged)
    return merged


def _authorization_of(row: Any, *, require_reservation_match: bool) -> GatewayAuthorization:
    (
        row_id,
        workspace_id,
        key_hash,
        reservation_id,
        model_id,
        provider,
        usage_type,
        estimated_microdollars,
        settled,
        created_at,
        payload,
        *typed_values,
    ) = row
    typed = dict(zip(AUTHORIZATION_READ_TYPED_COLUMNS, typed_values, strict=True))
    zero_reap_at = typed.get("zero_reap_at")
    zero_reap_at_str = _timestamp_string(zero_reap_at) if zero_reap_at is not None else None
    if typed["lease_mark"] is not None:
        _hold_marked_row(payload, {
            "id": row_id, "workspace_id": workspace_id, "key_hash": key_hash,
            "credit_reservation_id": reservation_id, "model_id": model_id, "provider": provider,
            "usage_type": usage_type, "estimated_microdollars": estimated_microdollars,
            "settled": settled,
            # A column can hold a time finer than what is read of it.
            "created_at": None if getattr(created_at, "nanosecond", 0) % 1000 else _timestamp_string(created_at),
            **{name: typed[name] for name in _PAYLOAD_COLUMNS},
        }, typed)
    if typed["lease_id"] is not None:
        # Its hold and its charge are the lease's, which its envelope alone asks:
        # without one it would be settled as a row whose hold is the workspace's, and
        # the workspace charged beside the lease.
        envelope = _payload_members(payload).get("fastpath_envelope")
        if not isinstance(envelope, str) or not envelope:
            raise AuthorizationDataError("a leased authorization has no envelope")
    if payload:
        decoded = _payload_members(payload)
        # Which request a row is, whose, which reservation is its own, and whose its
        # records are: each is written once with the row, in both places, and what
        # ends it goes by them. A row that lost its mark would be written by a settle
        # that the lease decided otherwise.
        for column, held, member in (
            ("authorization_id", row_id, "id"), ("workspace_id", workspace_id, "workspace_id"),
            ("key_hash", key_hash, "key_hash"), ("reservation_id", reservation_id, "credit_reservation_id"),
            ("lease_mark", typed["lease_mark"], "lease_mark"),
        ):
            if decoded.get(member) != held:
                raise AuthorizationDataError(f"authorization typed {column} disagrees with payload {member}")
        if require_reservation_match:
            if not isinstance(decoded["usage_type"], str):
                raise AuthorizationDataError(
                    "authorization payload usage_type must be a string for reservation consistency check"
                )
        authorization = _authorization_from_payload(json.dumps(_merged(decoded, typed)))
        authorization.settled = bool(settled)
        authorization.created_at = _timestamp_string(created_at)
        authorization.zero_reap_at = zero_reap_at_str
        return authorization
    if require_reservation_match:
        raise AuthorizationDataError(
            "authorization payload missing for reservation consistency check"
        )
    merged = _merged(None, typed)
    return GatewayAuthorization(
        id=str(row_id),
        workspace_id=str(workspace_id),
        key_hash=str(key_hash),
        model_id=str(model_id),
        provider=str(provider),
        usage_type=UsageType.coerce(usage_type),
        estimated_microdollars=int(estimated_microdollars),
        credit_reservation_id=(
            str(reservation_id) if reservation_id is not None else None
        ),
        settled=bool(settled),
        created_at=_timestamp_string(created_at),
        settlement=str(merged.get("settlement") or "local"),
        idempotency_fingerprint=merged.get("idempotency_fingerprint"),
        finalization_outcome=merged.get("finalization_outcome"),
        finalized_cost_microdollars=merged.get("finalized_cost_microdollars"),
        finalized_generation_id=merged.get("finalized_generation_id"),
        started_at=merged.get("started_at"),
        heartbeat_seq=merged.get("heartbeat_seq"),
        heartbeat_at=merged.get("heartbeat_at"),
        heartbeat_hash=merged.get("heartbeat_hash"),
        selected_endpoint_id=merged.get("selected_endpoint_id"),
        delivered_usage=merged.get("delivered_usage"),
        pricing_snapshot=merged.get("pricing_snapshot"),
        stage_d_boot_kid=merged.get("stage_d_boot_kid"),
        invocation_nonce=merged.get("invocation_nonce"),
        gateway_request_id=merged.get("gateway_request_id"),
        zero_reap_at=zero_reap_at_str,
        lease_mark=merged.get("lease_mark"),
        lease_id=merged.get("lease_id"),
    )


# All nonterminal post-authorize mutations of the typed authorization row are
# in storage_gcp_stage_d. Keep these facts out of request-local serialization.
# Terminal outputs are replaced below under settled=false; terminal_at is a
# separate retention column, never part of the payload. Stage D configuration
# and identity are fixed by authorize (including legacy creation).
_AUTHORIZATION_HEARTBEAT_FIELDS = (
    "heartbeat_seq", "heartbeat_at", "heartbeat_hash", "started_at",
    "selected_endpoint_id", "delivered_usage",
)


def _current_heartbeat_json_sql(column: str) -> str:
    # Match merge_authorization_typed_columns: non-NULL typed values win,
    # otherwise retain the CURRENT payload value (rolling payload-only rows).
    # Timestamp spelling matches _payload_timestamp, including optional micros.
    value = column
    if column in {"started_at", "heartbeat_at"}:
        value = (
            f"FORMAT_TIMESTAMP(IF(MOD(UNIX_MICROS({column}),1000000)=0,"
            f"'%Y-%m-%dT%H:%M:%SZ','%Y-%m-%dT%H:%M:%E6SZ'),{column},'UTC')"
        )
    return (
        f"IF({column} IS NULL,"
        f"JSON_QUERY(PARSE_JSON(payload),'$.{column}'),TO_JSON({value}))"
    )


# Read the live heartbeat facts in the UPDATE itself: no extra RPC, and a
# concurrent heartbeat conflicts with this write and is re-evaluated on retry.
def _settled_payload_sql() -> str:
    # Spanner requires constant JSON paths and literal/parameter create_if_missing,
    # so JSON_SET/JSON_REMOVE cannot express per-row key presence. Append only
    # non-null members as strings, then re-validate and canonicalize with PARSE_JSON.
    members = []
    for column in _AUTHORIZATION_HEARTBEAT_FIELDS:
        value = _current_heartbeat_json_sql(column)
        members.append(
            f"IF(COALESCE(JSON_TYPE({value}),'null')='null','',"
            f"CONCAT(',\"{column}\":',TO_JSON_STRING({value})))"
        )
    return (
        "TO_JSON_STRING(PARSE_JSON(CONCAT(SUBSTR(@payload,1,LENGTH(@payload)-1),"
        + ",".join(members) + ",'}')))"
    )


_SETTLED_PAYLOAD_SQL = _settled_payload_sql()


def mark_gateway_authorization_settled(
    transaction: Any,
    param_types: Any,
    authorization: GatewayAuthorization,
) -> int:
    """Mark billing settled while keeping repair metadata and TTL disabled."""
    sql, params, types = gateway_authorization_settled_statement(param_types, authorization)
    return transaction.execute_update(sql, params=params, param_types=types)


def gateway_authorization_settled_statement(
    param_types: Any, authorization: GatewayAuthorization,
) -> DmlStatement:
    """Build typed finalization, preserving live heartbeat facts in SQL."""
    typed = authorization_typed_columns(dataclasses.asdict(authorization))
    serialized_payload = _authorization_payload_json(
        authorization, exclude=_AUTHORIZATION_HEARTBEAT_FIELDS,
    )
    payload_error = "settled @payload must be a nonempty JSON object without heartbeat keys"
    try:
        payload_object = json.loads(serialized_payload)
    except json.JSONDecodeError as exc:
        raise ValueError(payload_error) from exc
    if (
        not serialized_payload.startswith("{")
        or not serialized_payload.endswith("}")
        or not isinstance(payload_object, dict)
        or not payload_object
        or any(column in payload_object for column in _AUTHORIZATION_HEARTBEAT_FIELDS)
    ):
        raise ValueError(payload_error)
    return (
        f"UPDATE tr_gateway_authorization SET settled=true, payload={_SETTLED_PAYLOAD_SQL}, "  # noqa: S608
        "finalization_outcome=@finalization_outcome, "
        "finalized_cost_microdollars=@finalized_cost_microdollars, "
        "gateway_request_id=@gateway_request_id "
        "WHERE authorization_id=@authorization_id AND settled=false",
        {
            "authorization_id": authorization.id,
            "payload": serialized_payload,
            "finalization_outcome": typed["finalization_outcome"],
            "finalized_cost_microdollars": typed["finalized_cost_microdollars"],
            "gateway_request_id": typed["gateway_request_id"],
        },
        {
            "authorization_id": param_types.STRING,
            "payload": param_types.STRING,
            "finalization_outcome": param_types.STRING,
            "finalized_cost_microdollars": param_types.INT64,
            "gateway_request_id": param_types.STRING,
        },
    )


def gateway_authorization_zero_reap_settle_statement(
    param_types: Any, authorization: GatewayAuthorization,
) -> DmlStatement:
    """Attach a delayed settle's generation facts to a zero-reaped row once."""
    generation_id = authorization.finalized_generation_id
    if not generation_id:
        raise ValueError("zero-reap settle update requires finalized_generation_id")
    serialized_payload = _authorization_payload_json(authorization)
    return (
        "UPDATE tr_gateway_authorization SET payload=@payload, "
        "finalized_generation_id=@finalized_generation_id, "
        "gateway_request_id=COALESCE(gateway_request_id, @gateway_request_id) "
        "WHERE authorization_id=@authorization_id AND settled=true "
        "AND zero_reap_at IS NOT NULL AND finalized_generation_id IS NULL",
        {
            "authorization_id": authorization.id,
            "payload": serialized_payload,
            "finalized_generation_id": generation_id,
            "gateway_request_id": authorization.gateway_request_id,
        },
        {
            "authorization_id": param_types.STRING,
            "payload": param_types.STRING,
            "finalized_generation_id": param_types.STRING,
            "gateway_request_id": param_types.STRING,
        },
    )


def gateway_authorization_zero_reap_mark_statement(
    param_types: Any,
    authorization_id: str,
) -> DmlStatement:
    """Stamp zero_reap_at with the commit timestamp.

    Must run after every other read or write of tr_gateway_authorization in the
    transaction because storing a commit timestamp forbids later table reads.
    """
    return (
        "UPDATE tr_gateway_authorization "
        "SET zero_reap_at=PENDING_COMMIT_TIMESTAMP() "
        "WHERE authorization_id=@authorization_id AND settled=true "
        "AND zero_reap_at IS NULL AND finalized_generation_id IS NULL",
        {"authorization_id": authorization_id},
        {"authorization_id": param_types.STRING},
    )


def read_gateway_authorization_by_gateway_request_id(
    reader: Any,
    param_types: Any,
    gateway_request_id: str,
) -> GatewayAuthorization | None:
    """Resolve single-call evidence without misattributing a multi-call trace."""

    rows = list(
        reader.execute_sql(
            "SELECT authorization_id FROM "
            "tr_gateway_authorization@{FORCE_INDEX=tr_gateway_authorization_by_trace_id} "
            "WHERE gateway_request_id=@gateway_request_id "
            "AND gateway_request_id IS NOT NULL LIMIT 2",
            params={"gateway_request_id": gateway_request_id},
            param_types={"gateway_request_id": param_types.STRING},
        )
    )
    if not rows:
        return None
    if len(rows) > 1:
        raise AmbiguousGatewayRequestId("multiple authorizations share the gateway request id")
    return read_gateway_authorization(reader, param_types, str(rows[0][0]))


def complete_gateway_authorization_retention(
    transaction: Any,
    param_types: Any,
    authorization_id: str,
    *,
    terminal_at: Any,
    outbox_available: bool = True,
) -> int:
    """Start the retention clock for a settled, replayable authorization.

    The settled predicate guards active authorizations. The NULL predicate makes
    retries idempotent without extending the 30-day replay/audit window.
    """
    return transaction.execute_update(
        _COMPLETE_GATEWAY_AUTHORIZATION_RETENTION_GUARDED_SQL
        if outbox_available
        else _COMPLETE_GATEWAY_AUTHORIZATION_RETENTION_SQL,
        params={
            "authorization_id": authorization_id,
            "terminal_at": terminal_at,
        },
        param_types={
            "authorization_id": param_types.STRING,
            "terminal_at": param_types.TIMESTAMP,
        },
    )


def clear_gateway_authorization_retention(
    transaction: Any, param_types: Any, authorization_id: str,
) -> int:
    sql, params, types = gateway_authorization_retention_clear_statement(param_types, authorization_id)
    return transaction.execute_update(sql, params=params, param_types=types)


def gateway_authorization_retention_clear_statement(
    param_types: Any, authorization_id: str,
) -> DmlStatement:
    """Make an authorization TTL-ineligible while durable repair is outstanding."""
    return (
        "UPDATE tr_gateway_authorization SET terminal_at=NULL "
        "WHERE authorization_id=@authorization_id AND terminal_at IS NOT NULL",
        {"authorization_id": authorization_id},
        {"authorization_id": param_types.STRING},
    )


def _authorization_from_payload(payload: str) -> GatewayAuthorization:
    data = json.loads(payload)
    known = {field.name for field in dataclasses.fields(GatewayAuthorization)}
    return GatewayAuthorization(**{key: value for key, value in data.items() if key in known})


def _timestamp_string(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=UTC)
        return value.astimezone(UTC).isoformat().replace("+00:00", "Z")
    raise TypeError("gateway authorization created_at is not a timestamp")
