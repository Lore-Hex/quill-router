"""Spanner-backed API key + gateway-authorization lifecycle.

Sibling of InMemoryApiKeys (storage_keys.py). Both expose the same public
surface (create / get_by_hash / get_by_raw / list_for_workspace / delete /
update / reserve_limit / settle_limit / refund_limit /
create_gateway_authorization / get_gateway_authorization /
mark_gateway_authorization_settled / add_usage); SpannerStore's
public methods become thin one-line delegations.
"""

from __future__ import annotations

import hashlib
import uuid
from typing import Any

from trusted_router.scopes import batch_marked, validate_api_key_scopes
from trusted_router.security import (
    hash_api_key,
    key_label,
    lookup_hash_api_key,
    new_api_key,
    new_hash_salt,
    new_key_id,
    verify_api_key,
)
from trusted_router.spend_windows import KeyLimitReserveResult
from trusted_router.storage_gcp_codec import workspace_key_id as _workspace_key_id
from trusted_router.storage_gcp_counters import (
    KEY_LIMIT_COLUMNS,
    key_limit_mirror_rows,
    key_usage_shard_count,
)
from trusted_router.storage_gcp_io import SpannerIO, run_in_transaction_with_retry
from trusted_router.storage_gcp_key_limit_mirror import write_key_limit_rows
from trusted_router.storage_key_patch import TYPED_LIMIT_PATCH_FIELDS, apply_key_patch
from trusted_router.storage_key_usage import api_key_from_json, api_key_usage_snapshot
from trusted_router.storage_models import (
    ApiKey,
    ApiKeyUsageSnapshot,
    GatewayAuthorization,
    Workspace,
    _is_byok,
)
from trusted_router.types import UsageType

# The typed-DML-owned counter columns of tr_key_limit, in the order the typed
# limit update reads them after `shard`.
KEY_LIMIT_COUNTER_COLUMNS = (
    "usage",
    "byok_usage",
    "reserved",
    "day_usage",
    "day_start",
    "week_usage",
    "week_start",
    "month_usage",
    "month_start",
)

_CONSOLE_API_KEYS_SQL = """
    /* console_api_keys */
    WITH key_page AS (
      SELECT key_record.id, key_record.body
      FROM tr_entities AS key_index
      JOIN tr_entities AS key_record
        ON key_record.kind='api_key'
       AND key_record.id=JSON_VALUE(key_index.body, '$.key_id')
       AND JSON_VALUE(key_record.body, '$.hash')=key_record.id
      WHERE key_index.kind='api_key_by_workspace'
        AND STARTS_WITH(key_index.id, @prefix)
        AND key_index.id=CONCAT(@workspace_id, '#', key_record.id)
        AND JSON_VALUE(key_record.body, '$.workspace_id')=@workspace_id
        AND (@include_disabled OR COALESCE(JSON_VALUE(key_record.body, '$.disabled'), 'false') != 'true')
      ORDER BY JSON_VALUE(key_record.body, '$.created_at') DESC, key_record.id
      LIMIT @limit OFFSET @offset
    )
    SELECT
      key_record.body,
      key_limit.shard,
      key_limit.usage,
      key_limit.byok_usage,
      key_limit.reserved,
      key_limit.day_usage,
      key_limit.day_start,
      key_limit.week_usage,
      key_limit.week_start,
      key_limit.month_usage,
      key_limit.month_start
    FROM key_page AS key_record
    LEFT JOIN tr_key_limit AS key_limit
      ON key_limit.key_hash=key_record.id
     AND key_limit.shard>=0
     AND key_limit.shard<COALESCE(
       CAST(JSON_VALUE(key_record.body, '$.usage_shard_count') AS INT64),
       1
     )
    ORDER BY JSON_VALUE(key_record.body, '$.created_at') DESC,
             key_record.id,
             key_limit.shard
"""

class _Assignment:
    """Only absence matters. A present JSON null must never look absent."""

    def __init__(self, **fields: Any) -> None:
        pass


class SpannerApiKeys:
    def __init__(self, io: SpannerIO) -> None:
        self._io = io

    # ── API key CRUD ────────────────────────────────────────────────────
    def create(
        self,
        *,
        workspace_id: str,
        name: str,
        creator_user_id: str | None,
        management: bool = False,
        raw_key: str | None = None,
        limit_microdollars: int | None = None,
        limit_reset: str | None = None,
        include_byok_in_limit: bool = True,
        expires_at: str | None = None,
        limit_daily_microdollars: int | None = None,
        limit_weekly_microdollars: int | None = None,
        limit_monthly_microdollars: int | None = None,
        budget_alert_only: bool = False,
        budget_strict: bool = False,
        python_admission_only: bool = False,
        tags: dict[str, str] | None = None,
        scopes: list[str] | None = None,
        app_id: str = "",
        usage_shard_count: int = 1,
    ) -> tuple[str, ApiKey]:
        validated_scopes = validate_api_key_scopes(scopes, management=management)
        raw = raw_key or new_api_key()
        key_id = new_key_id()
        salt = new_hash_salt()
        lookup_hash = lookup_hash_api_key(raw)
        key = ApiKey(
            hash=key_id,
            salt=salt,
            secret_hash=hash_api_key(raw, salt),
            lookup_hash=lookup_hash,
            name=name,
            label=key_label(raw),
            workspace_id=workspace_id,
            creator_user_id=creator_user_id,
            scopes=validated_scopes,
            app_id=app_id,
            management=management,
            limit_microdollars=limit_microdollars,
            limit_reset=limit_reset,
            include_byok_in_limit=include_byok_in_limit,
            expires_at=expires_at,
            limit_daily_microdollars=limit_daily_microdollars,
            limit_weekly_microdollars=limit_weekly_microdollars,
            limit_monthly_microdollars=limit_monthly_microdollars,
            budget_alert_only=budget_alert_only,
            budget_strict=budget_strict,
            python_admission_only=python_admission_only,
            tags=dict(tags or {}),
            usage_shard_count=usage_shard_count,
        )

        def create_txn(transaction: Any) -> None:
            # Recheck under the write transaction. A fresh key on a reserved
            # workspace or a reused digest must never gain ordinary authority.
            workspace = self._io.read_entity_tx(transaction, "workspace", workspace_id, Workspace)
            if workspace is not None and (workspace.id != workspace_id or batch_marked(workspace)):
                raise ValueError("workspace unavailable")
            # Ordinary internal storage also supports keys created before
            # their workspace. The independent assignments must both be
            # authoritatively absent even then. A malformed row must raise.
            for kind, identity in (("batch_run_binding", lookup_hash), ("batch_run_workspace", workspace_id)):
                if self._io.read_entity_tx(transaction, kind, identity, _Assignment) is not None:
                    raise ValueError("API key unavailable")
            # A new key's rows: an insert, which never overwrites a mirror,
            # checked by the chokepoint before anything is buffered.
            write_key_limit_rows(
                transaction,
                self._io.param_types,
                key_hash=key.hash,
                columns=KEY_LIMIT_COLUMNS,
                values=key_limit_mirror_rows(
                    key.hash,
                    key,
                    self._io.spanner_module.COMMIT_TIMESTAMP,
                ),
                mutation="insert",
            )
            self._io.write_entity_tx(transaction, "api_key", key.hash, key)
            self._io.write_entity_tx(transaction, "api_key_lookup", lookup_hash, {"key_id": key.hash})
            self._io.write_entity_tx(
                transaction,
                "api_key_by_workspace",
                _workspace_key_id(workspace_id, key.hash),
                {"key_id": key.hash},
            )

        # A read-write transaction, not a single-use batch: its commit names
        # the transaction, so a commit the transport resends after a lost
        # response is idempotent. A batch's commit may be applied again
        # (CommitRequest.single_use_transaction), and the mirror's insert would
        # then fail a create that had committed, never returning the secret.
        run_in_transaction_with_retry(self._io.database, create_txn)
        return raw, key

    def get_by_hash(self, key_hash: str) -> ApiKey | None:
        return self._io.read_entity("api_key", key_hash, ApiKey)

    def get_by_lookup_hash(self, lookup_hash: str) -> ApiKey | None:
        lookup = self._io.read_entity("api_key_lookup", lookup_hash, dict)
        if not lookup:
            return None
        return self.get_by_hash(str(lookup["key_id"]))

    def get_by_raw(self, raw_key: str) -> ApiKey | None:
        lookup = self._io.read_entity("api_key_lookup", lookup_hash_api_key(raw_key), dict)
        if not lookup:
            return None
        key = self.get_by_hash(str(lookup["key_id"]))
        if key is not None and verify_api_key(raw_key, key.salt, key.secret_hash):
            return key
        return None

    def list_for_workspace(self, workspace_id: str) -> list[ApiKey]:
        refs = self._io.list_entities("api_key_by_workspace", prefix=f"{workspace_id}#", cls=dict)
        keys: list[ApiKey] = []
        for ref in refs:
            key = self.get_by_hash(str(ref["key_id"]))
            if key is not None and key.workspace_id == workspace_id:
                keys.append(key)
        keys.sort(key=lambda item: item.created_at, reverse=True)
        return keys

    def list_with_usage_for_workspace(
        self,
        workspace_id: str,
        *,
        limit: int | None = None,
        offset: int = 0,
        include_disabled: bool = True,
    ) -> list[ApiKeyUsageSnapshot]:
        """Fetch every page key and all configured usage shards in one RPC.

        The snapshot is deliberately strong.  Key creation, deletion, and
        budget edits are management operations with read-your-write semantics;
        weakening the combined read just to make display counters stale would
        make the newly-created or deleted key itself stale too.
        """
        max_int64 = 2**63 - 1
        if offset >= max_int64:
            return []
        # Spanner evaluates LIMIT + OFFSET internally. An unbounded page must
        # leave room for its offset rather than passing INT64_MAX as its limit.
        page_limit = min(limit if limit is not None else max_int64, max_int64 - offset)
        pt = self._io.param_types
        with self._io.database.snapshot() as snapshot:
            rows = list(
                snapshot.execute_sql(
                    _CONSOLE_API_KEYS_SQL,
                    params={
                        "workspace_id": workspace_id,
                        "prefix": f"{workspace_id}#",
                        "include_disabled": include_disabled,
                        "limit": page_limit,
                        "offset": offset,
                    },
                    param_types={
                        "workspace_id": pt.STRING,
                        "prefix": pt.STRING,
                        "include_disabled": pt.BOOL,
                        "limit": pt.INT64,
                        "offset": pt.INT64,
                    },
                )
            )

        grouped: dict[str, tuple[ApiKey, list[list[Any]]]] = {}
        for row in rows:
            api_key = api_key_from_json(row[0])
            # SQL carries the same ownership predicate.  Keep the boundary in
            # Python as defense in depth if a future query edit or backend
            # adapter returns a broader row set.
            if api_key.workspace_id != workspace_id:
                continue
            entry = grouped.setdefault(api_key.hash, (api_key, []))
            if row[1] is not None:
                entry[1].append(list(row[1:]))
        return [
            api_key_usage_snapshot(api_key, usage_rows) for api_key, usage_rows in grouped.values()
        ]

    def delete(self, key_hash: str) -> bool:
        return self._delete_batch([key_hash], workspace_id=None)[key_hash]

    def delete_many(self, workspace_id: str, key_hashes: list[str]) -> dict[str, bool]:
        hashes = sorted(set(key_hashes))
        results: dict[str, bool] = {}
        for start in range(0, len(hashes), 100):
            results.update(self._delete_batch(hashes[start:start + 100], workspace_id))
        return results

    def _delete_batch(
        self, key_hashes: list[str], workspace_id: str | None,
    ) -> dict[str, bool]:
        """Read ownership and delete the key plus both indexes in one commit.

        Keep typed accounting rows, as before: an in-flight settlement may
        still refer to the revoked credential.
        """
        pt = self._io.param_types

        def delete_batch_txn(transaction: Any) -> dict[str, bool]:
            rows = list(transaction.execute_sql(
                "SELECT id, body FROM tr_entities WHERE kind=@kind "
                "AND id IN UNNEST(@ids) ORDER BY id",
                params={"kind": "api_key", "ids": key_hashes},
                param_types={"kind": pt.STRING, "ids": pt.Array(pt.STRING)},
            ))
            results = dict.fromkeys(key_hashes, False)
            entity_keys = []
            for key_id, body in rows:
                key = api_key_from_json(body)
                if key.hash != key_id or (
                    workspace_id is not None and key.workspace_id != workspace_id
                ):
                    continue
                results[key_id] = True
                entity_keys.extend([
                    ("api_key", key_id),
                    ("api_key_lookup", key.lookup_hash),
                    ("api_key_by_workspace", _workspace_key_id(key.workspace_id, key_id)),
                ])
            if entity_keys:
                transaction.delete(
                    "tr_entities", self._io.spanner_module.KeySet(keys=sorted(entity_keys)),
                )
            return results

        return run_in_transaction_with_retry(self._io.database, delete_batch_txn)

    def update(self, key_hash: str, patch: dict[str, Any]) -> ApiKey | None:
        key = self.get_by_hash(key_hash)
        if key is None:
            return None
        if not (TYPED_LIMIT_PATCH_FIELDS & patch.keys()):
            # Metadata edits do not touch typed counter configuration. Besides
            # avoiding unnecessary hot-row writes, this preserves an existing
            # escrow partition exactly.
            # Re-read under the write transaction: an older JSON snapshot
            # must not undo a concurrent reshard's count and orphan live rows.
            def metadata_txn(transaction: Any) -> ApiKey | None:
                current = self._io.read_entity_tx(transaction, "api_key", key_hash, ApiKey)
                if current is None:
                    return None
                apply_key_patch(current, patch)
                self._io.write_entity_tx(transaction, "api_key", key_hash, current)
                return current

            return run_in_transaction_with_retry(self._io.database, metadata_txn)

        # A cap edit must repartition against strongly-read usage and holds in
        # the same transaction. A snapshot followed by a batch could race an
        # authorize and accidentally mint headroom on another shard.
        pt = self._io.param_types

        def txn(transaction: Any) -> ApiKey | None:
            current = self._io.read_entity_tx(
                transaction,
                "api_key",
                key_hash,
                ApiKey,
            )
            if current is None:
                return None
            apply_key_patch(current, patch)
            shard_count = key_usage_shard_count(current)
            usage_rows = list(
                transaction.execute_sql(
                    "SELECT shard, usage, byok_usage, reserved, day_usage, day_start, "
                    "week_usage, week_start, month_usage, month_start "
                    "FROM tr_key_limit WHERE key_hash=@kh AND shard>=0 "
                    "AND shard<@shard_count ORDER BY shard",
                    params={"kh": key_hash, "shard_count": shard_count},
                    param_types={"kh": pt.STRING, "shard_count": pt.INT64},
                )
            )
            config_rows = key_limit_mirror_rows(
                current.hash,
                current,
                self._io.spanner_module.COMMIT_TIMESTAMP,
                usage_rows=[row[:4] for row in usage_rows],
            )
            # Write every shard's counters back exactly as this transaction
            # read them. A mutation that leaves them out is not safe on this
            # table: the Spanner emulator resets omitted DEFAULT columns when
            # the primary key has a DEFAULT column (tr_key_limit.shard does),
            # so a limit edit zeroed `reserved` and `usage` there, and a frozen
            # key was left with headroom. This transaction read the rows, so no
            # concurrent reserve can commit between that read and this write.
            counters = {int(row[0]): tuple(row[1:]) for row in usage_rows}
            self._io.write_entity_tx(transaction, "api_key", current.hash, current)
            write_key_limit_rows(
                transaction,
                pt,
                key_hash=current.hash,
                columns=KEY_LIMIT_COLUMNS + KEY_LIMIT_COUNTER_COLUMNS,
                values=[config + counters[int(config[1])] for config in config_rows],
                mutation="insert_or_update",
            )
            return current

        return run_in_transaction_with_retry(self._io.database, txn)

    # ── Per-key spend-cap lifecycle ─────────────────────────────────────
    def reserve_limit(
        self,
        key_hash: str,
        amount_microdollars: int,
        *,
        usage_type: str,
    ) -> KeyLimitReserveResult:
        def txn(transaction: Any) -> int:
            key = self._io.read_entity_tx(transaction, "api_key", key_hash, ApiKey)
            if key is not None and key.budget_strict:
                raise ValueError("strict budgets require typed gateway authorization")
            if key is None or key.limit_microdollars is None:
                return 0
            if _is_byok(usage_type) and not key.include_byok_in_limit:
                return 0
            used = key.usage_microdollars
            if key.include_byok_in_limit:
                used += key.byok_usage_microdollars
            available = key.limit_microdollars - used - key.reserved_microdollars
            if amount_microdollars > available:
                raise ValueError("key limit exceeded")
            key.reserved_microdollars += amount_microdollars
            self._io.write_entity_tx(transaction, "api_key", key.hash, key)
            return amount_microdollars

        reserved = run_in_transaction_with_retry(self._io.database, txn)
        # This retired JSON-counter path has no authoritative spend-window
        # counters. Production gateway authorization uses the typed path below;
        # never fabricate window headers here from stale JSON mirrors.
        return KeyLimitReserveResult(None, int(reserved))

    def settle_limit(
        self,
        key_hash: str,
        reserved_microdollars: int,
        actual_microdollars: int,
        *,
        usage_type: str,
    ) -> None:
        self._release_limit(key_hash, reserved_microdollars, usage_type=usage_type)
        _ = actual_microdollars

    def refund_limit(
        self,
        key_hash: str,
        reserved_microdollars: int,
        *,
        usage_type: str,
    ) -> None:
        self._release_limit(key_hash, reserved_microdollars, usage_type=usage_type)

    def add_usage(self, key_hash: str, cost_microdollars: int, *, is_byok: bool) -> None:
        """Roll a settled generation's actual cost into the key counters.
        Standalone txn so callers can compose it with their own writes."""

        def txn(transaction: Any) -> None:
            key = self._io.read_entity_tx(transaction, "api_key", key_hash, ApiKey)
            if key is None:
                return
            if is_byok:
                key.byok_usage_microdollars += cost_microdollars
            else:
                key.usage_microdollars += cost_microdollars
            self._io.write_entity_tx(transaction, "api_key", key.hash, key)

        run_in_transaction_with_retry(self._io.database, txn)

    def _release_limit(
        self,
        key_hash: str,
        reserved_microdollars: int,
        *,
        usage_type: str,
    ) -> None:
        # Avoid mutating the hot key row for reservations without a hold.
        # Positive holds must still release after cap/configuration edits.
        if reserved_microdollars <= 0:
            return

        def txn(transaction: Any) -> None:
            key = self._io.read_entity_tx(transaction, "api_key", key_hash, ApiKey)
            if key is None:
                return
            key.reserved_microdollars = max(0, key.reserved_microdollars - reserved_microdollars)
            self._io.write_entity_tx(transaction, "api_key", key.hash, key)

        _ = usage_type
        run_in_transaction_with_retry(self._io.database, txn)

    # ── Gateway authorizations ──────────────────────────────────────────
    def create_gateway_authorization(
        self,
        *,
        workspace_id: str,
        key_hash: str,
        model_id: str,
        provider: str,
        usage_type: UsageType | str,
        estimated_microdollars: int,
        credit_reservation_id: str | None,
        key_reserved_microdollars: int | None = None,
        authorization_id: str | None = None,
        requested_model_id: str | None = None,
        candidate_model_ids: list[str] | None = None,
        region: str | None = None,
        endpoint_id: str | None = None,
        candidate_endpoint_ids: list[str] | None = None,
        idempotency_key: str | None = None,
        tags: dict[str, str] | None = None,
        idempotency_fingerprint: str | None = None,
        app_id: str = "",
        app_markup_basis_points: int = 0,
        receipt_fee_basis_points: int = 0,
        rampart_fee_basis_points: int = 0,
        app_owner_user_id: str = "",
        custom_model_id: str | None = None,
        custom_model_revision: int | None = None,
        custom_model_markup_basis_points: int = 0,
        custom_model_owner_user_id: str = "",
        user_provided_model_id: str | None = None,
        user_provided_model_revision: int | None = None,
        user_model_prompt_price_microdollars_per_m: int | None = None,
        user_model_completion_price_microdollars_per_m: int | None = None,
        user_model_owner_user_id: str | None = None,
        additional_cost_reservation_microdollars: int = 0,
        native_batch_eligible: bool = False,
        video_pricing_snapshot: str | None = None,
        pricing_snapshot: str | None = None,
        candidate_tariffs: str | None = None,
        stage_d_reason: str | None = None,
        settlement: str = "local",
        expires_at: str | None = None,
        deferred_cap_microdollars: int | None = None,
        invocation_nonce: str | None = None,
        gateway_request_id: str | None = None,
        expected_pause_epoch: int | None = None,
        trust_eligibility_enabled: bool = False,
        created_at: str | None = None,
    ) -> GatewayAuthorization:
        if deferred_cap_microdollars is not None:
            # Deferred settlement is a PEER-plane mechanism: a plane spending
            # on credit at some other plane's ledger. This is the HOME plane's
            # own store, so a caller asking it to defer has a configuration
            # error, and silently ignoring the argument would admit spend
            # against a cap that is not being enforced anywhere.
            raise NotImplementedError(
                "deferred settlement is not available on the home plane's store"
            )
        existing = (
            self.get_gateway_authorization_by_idempotency_key(
                workspace_id, key_hash, idempotency_key,
                trust_eligibility_enabled=trust_eligibility_enabled,
            )
            if idempotency_key is not None
            else None
        )
        if existing is not None:
            return existing
        auth = GatewayAuthorization(
            id=authorization_id or f"gwa-{uuid.uuid4().hex}",
            workspace_id=workspace_id,
            key_hash=key_hash,
            model_id=model_id,
            provider=provider,
            usage_type=UsageType.coerce(usage_type),
            estimated_microdollars=estimated_microdollars,
            credit_reservation_id=credit_reservation_id,
            key_reserved_microdollars=key_reserved_microdollars,
            settlement=settlement,
            expires_at=expires_at,
            requested_model_id=requested_model_id,
            candidate_model_ids=list(candidate_model_ids or []),
            region=region,
            endpoint_id=endpoint_id,
            candidate_endpoint_ids=list(candidate_endpoint_ids or []),
            idempotency_key=idempotency_key,
            tags=dict(tags or {}),
            idempotency_fingerprint=idempotency_fingerprint,
            app_id=app_id,
            app_markup_basis_points=app_markup_basis_points,
            receipt_fee_basis_points=receipt_fee_basis_points,
            rampart_fee_basis_points=rampart_fee_basis_points or None,
            app_owner_user_id=app_owner_user_id,
            custom_model_id=custom_model_id,
            custom_model_revision=custom_model_revision,
            custom_model_markup_basis_points=custom_model_markup_basis_points,
            custom_model_owner_user_id=custom_model_owner_user_id,
            user_provided_model_id=user_provided_model_id,
            user_provided_model_revision=user_provided_model_revision,
            user_model_prompt_price_microdollars_per_m=(user_model_prompt_price_microdollars_per_m),
            user_model_completion_price_microdollars_per_m=(
                user_model_completion_price_microdollars_per_m
            ),
            user_model_owner_user_id=user_model_owner_user_id,
            additional_cost_reservation_microdollars=additional_cost_reservation_microdollars,
            native_batch_eligible=native_batch_eligible,
           video_pricing_snapshot=video_pricing_snapshot,
            pricing_snapshot=pricing_snapshot,
            candidate_tariffs=candidate_tariffs,
            stage_d_reason=stage_d_reason,
            invocation_nonce=invocation_nonce,
            gateway_request_id=gateway_request_id,
        )
        if created_at is not None:
            # The caller's instant, which priced the request; settlement
            # prices at it.
            auth.created_at = created_at
        if not trust_eligibility_enabled:
            if idempotency_key is None:
                self._io.write_entity("gateway_authorization", auth.id, auth)
                return auth
            with self._io.database.batch() as batch:
                self._io.write_entity_batch(batch, "gateway_authorization", auth.id, auth)
                self._io.write_entity_batch(
                    batch,
                    "gateway_authorization_idempotency",
                    _gateway_authorization_idempotency_index_id(
                        workspace_id, key_hash, idempotency_key
                    ),
                    {"authorization_id": auth.id},
                )
            return auth

        from trusted_router.storage_legacy_trust import create_spanner_legacy_authorization
        index_id = (_gateway_authorization_idempotency_index_id(workspace_id, key_hash, idempotency_key)
                    if idempotency_key is not None else None)
        return create_spanner_legacy_authorization(self, auth, index_id, expected_pause_epoch=expected_pause_epoch)

    def get_gateway_authorization(self, authorization_id: str) -> GatewayAuthorization | None:
        return self._io.read_entity("gateway_authorization", authorization_id, GatewayAuthorization)

    def get_gateway_authorization_by_idempotency_key(
        self, workspace_id: str, key_hash: str, idempotency_key: str,
        *, trust_eligibility_enabled: bool = False,
    ) -> GatewayAuthorization | None:
        ref = self._io.read_entity(
            "gateway_authorization_idempotency",
            _gateway_authorization_idempotency_index_id(workspace_id, key_hash, idempotency_key),
            dict,
        )
        if not ref:
            return None
        if trust_eligibility_enabled and ref.get("reason") == "billing_paused":
            from trusted_router.storage_legacy_trust import BillingPausedError
            raise BillingPausedError()
        return self.get_gateway_authorization(str(ref["authorization_id"]))

    def mark_gateway_authorization_settled(self, authorization_id: str) -> None:
        authorization = self.get_gateway_authorization(authorization_id)
        if authorization is None:
            return
        authorization.settled = True
        self._io.write_entity("gateway_authorization", authorization_id, authorization)


def _gateway_authorization_idempotency_index_id(
    workspace_id: str, key_hash: str, idempotency_key: str
) -> str:
    digest = hashlib.sha256(idempotency_key.encode("utf-8")).hexdigest()
    return f"{workspace_id}#{key_hash}#{digest}"
