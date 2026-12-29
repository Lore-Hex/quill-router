from __future__ import annotations

import contextlib
import copy
import dataclasses
import datetime as dt
import hmac
import json
import logging
import os
import threading
import time
import uuid
from collections.abc import Callable, Sequence
from typing import Any, Literal, TypeVar, cast

from trusted_router import phone_verification, pool_budget
from trusted_router import storage_gcp_credit_transfer as spanner_credit_transfer
from trusted_router.creator_identity import local_creator_username, validate_creator_username
from trusted_router.credit_refusal_read import HEAL as HEAL_READ
from trusted_router.credit_refusal_read import REBALANCE as REBALANCE_READ
from trusted_router.credit_refusal_read import CreditRefusalRead, LeaseUnderFloor
from trusted_router.custom_model_billing import (
    user_model_authorization_id_from_payout_event_id,
)
from trusted_router.custom_model_markup_billing import (
    custom_model_markup_authorization_id_from_payout_event_id,
)
from trusted_router.design_jobs import DesignJobs
from trusted_router.gateway_boot import GATEWAY_BOOT_KIND, GatewayBoot
from trusted_router.money import (
    DEFAULT_SIGNUP_CREDIT_MICRODOLLARS,
    check_auto_refill_settings,
    require_remembered_refusal_id,
)
from trusted_router.operational_analytics_freshness import (
    BACKEND_DIRECT,
    BACKEND_SPANNER,
    OUTBOX_HEARTBEAT_ID,
    OUTBOX_HEARTBEAT_KIND,
    OUTBOX_HEARTBEAT_TABLE,
    REASON_NOT_CONFIGURED,
    REASON_POLLER_STALE,
    REASON_UNREACHABLE,
    OutboxFreshness,
    OutboxHeartbeat,
)
from trusted_router.receipt_keys import (
    RECEIPT_KEY_KIND,
    ReceiptKeyWriteOutcome,
    merge_receipt_key_observation,
    ordered_receipt_key_page,
    receipt_key_entity_id,
    receipt_key_kid_collides,
    with_receipt_attestation_sha256,
)
from trusted_router.refill_claim import (
    RefillClaim,
    decide_claim,
    lift_decline_stop,
    record_result,
    refill_now,
)
from trusted_router.routable_payouts import (
    EARNINGS_CASHOUT_EXTERNAL_KIND,
    EARNINGS_CASHOUT_IDEMPOTENCY_KIND,
    EARNINGS_CASHOUT_KIND,
    EARNINGS_CASHOUT_PAYABLE_KIND,
    ROUTABLE_PAID_STATUSES,
    ROUTABLE_PAYOUT_PROFILE_COMPANY_KIND,
    ROUTABLE_PAYOUT_PROFILE_KIND,
    ROUTABLE_PENDING_STATUSES,
    payout_entity_id,
    validate_routable_release_status,
)
from trusted_router.safe_logging import safe_log
from trusted_router.scopes import batch_marked
from trusted_router.security import lookup_hash_api_key, verify_api_key
from trusted_router.spend_windows import KeyLimitReserveResult
from trusted_router.storage import (
    AcquisitionAttribution,
    ActivationReminderTask,
    AdverseTrustEvent,
    AdverseTrustResult,
    ApiKey,
    ApiKeyUsageSnapshot,
    AuthSession,
    BroadcastDeliveryJob,
    BroadcastDestination,
    ByokProviderConfig,
    ConsentRequest,
    CreditAccount,
    CreditProvenance,
    CreditTransfer,
    CustomModel,
    EmailSendBlock,
    EncryptedSecretEnvelope,
    GatewayAuthorization,
    Generation,
    GoogleAdsConversion,
    Member,
    OAuthApp,
    OAuthAuthorizationCode,
    ProviderAccessGrant,
    ProviderBenchmarkSample,
    RateLimitHit,
    Reservation,
    SignupResult,
    SyntheticProbeSample,
    SyntheticRollup,
    TrustEvent,
    TrustOverride,
    User,
    UserProvidedModel,
    VerificationToken,
    VideoJob,
    WalletChallenge,
    Workspace,
    iso_now,
    normalize_provider_access_role,
    normalize_provider_access_slug,
)
from trusted_router.storage_auth_context import build_session_auth_context
from trusted_router.storage_codec import fits_a_row
from trusted_router.storage_design_jobs import spanner_design_jobs
from trusted_router.storage_errors import (
    CreditHeadroomRaced,
    CreditRebalanceBusy,
    LeasedAuthorizationSettled,
    LeasedOutcomeUnknown,
    StoreConflict,
    StoreUnavailable,
    ZeroReapAuthorizationSettled,
    is_duplicate_key_error,
    is_precondition_error,
    is_transient_store_error,
)
from trusted_router.storage_gcp_analytics_outbox import SpannerAnalyticsOutbox
from trusted_router.storage_gcp_attribution import SpannerAcquisitionAttribution
from trusted_router.storage_gcp_auth_sessions import SpannerAuthSessions
from trusted_router.storage_gcp_batch_dml import DmlStatement
from trusted_router.storage_gcp_broadcast import SpannerBroadcastDestinations
from trusted_router.storage_gcp_byok import SpannerByok
from trusted_router.storage_gcp_channel_failover import (
    bind_session_pool,
    channel_failover_enabled,
    install_spanner_channel_failover,
)
from trusted_router.storage_gcp_codec import (
    SIGNUP_CREDIT_DOMAIN_KIND,
    STARTER_SESSION_KIND,
    email_domain,
    starter_session_holder,
    starter_session_needs_write,
)
from trusted_router.storage_gcp_codec import (
    generation_workspace_id as _generation_workspace_id,
)
from trusted_router.storage_gcp_codec import (
    json_body as _json_body,
)
from trusted_router.storage_gcp_codec import (
    member_id as _member_id,
)
from trusted_router.storage_gcp_codec import (
    normalize_email as _normalize_email,
)
from trusted_router.storage_gcp_counter_dml import (
    credit_credit_shard,
    debit_credit_shard,
    debit_workspace_credit,
    delete_entity_dml,
    insert_entity_dml_at,
    lock_key_row_statement,
    update_entity_body_dml,
)
from trusted_router.storage_gcp_counters import (
    CREDIT_BALANCE_COLUMNS,
    CREDIT_BALANCE_TABLE,
    DEFAULT_NEW_BILLING_SHARDS,
    UNSHARDED,
    credit_balance_seed_rows,
    credit_shard_count,
    distribute_credit_amount,
    key_usage_shard_count,
    leased_key_usage_shard,
)
from trusted_router.storage_gcp_credit_debt import CreditRowsIncomplete
from trusted_router.storage_gcp_credit_debt import cover_or_mark as cover_or_mark_credit
from trusted_router.storage_gcp_credit_debt import take_inflow as take_credit_inflow
from trusted_router.storage_gcp_credit_shards import (
    CreditShardConfigurationMissingError,
    CreditShardCountCache,
    randomized_credit_shards,
)
from trusted_router.storage_gcp_custom_models import SpannerCustomModels
from trusted_router.storage_gcp_email_blocks import SpannerEmailBlocks
from trusted_router.storage_gcp_generations import SpannerGenerations
from trusted_router.storage_gcp_group_buy import SpannerBedrockGroupBuy
from trusted_router.storage_gcp_io import (
    SpannerIO,
    commit_never_sent,
    configure_spanner_rpc_deadlines,
    run_in_transaction_with_retry,
    shared_rpc_budget_remaining,
    spanner_rpc_budget,
)
from trusted_router.storage_gcp_keys import SpannerApiKeys
from trusted_router.storage_gcp_oauth_apps import SpannerOAuthApps
from trusted_router.storage_gcp_oauth_codes import SpannerOAuthCodes
from trusted_router.storage_gcp_operational_analytics_outbox import (
    SpannerOperationalAnalyticsOutbox,
)
from trusted_router.storage_gcp_rate_limits import SpannerRateLimits
from trusted_router.storage_gcp_request_records import (
    AuthorizationDataError,
    read_gateway_authorization,
    read_gateway_authorization_by_gateway_request_id,
)
from trusted_router.storage_gcp_settle_outbox import SpannerSettleOutbox
from trusted_router.storage_gcp_transport_watch import watch_spanner_transport
from trusted_router.storage_gcp_trust import (
    TRUST_EVENT_COLUMNS,
    _read_payment_tx,
    absorb_unrecovered_recovery_tx,
    apply_adverse_trust_event_tx,
    drain_matching_trust_inbox_tx,
    insert_credit_trust_event,
    insert_trust_inbox_tx,
    recompute_workspace_trust_tier_tx,
    trust_event_row,
)
from trusted_router.storage_gcp_user_models import SpannerUserProvidedModels
from trusted_router.storage_gcp_verification_tokens import SpannerVerificationTokens
from trusted_router.storage_gcp_video_jobs import SpannerVideoJobs
from trusted_router.storage_gcp_wallet_challenges import SpannerWalletChallenges
from trusted_router.storage_key_usage import (
    CHAT_BROWSER_KEY_INDEX_KIND,
    api_key_usage_from_typed,
    chat_browser_key_index_body,
    chat_browser_key_index_expired,
    chat_browser_key_index_id,
    chat_browser_key_index_prefix,
    freeze_chat_browser_keys,
    is_users_chat_browser_key,
)
from trusted_router.storage_models import (
    EMAIL_ATTACH_ALREADY_VERIFIED,
    EMAIL_ATTACH_ATTACHED,
    EMAIL_ATTACH_MISSING_USER,
    EMAIL_ATTACH_TAKEN,
    MANAGER_ROLES,
    TOPUP_FAILURE_EMAIL_USER_KIND,
    TOPUP_FAILURE_NOTICE_KIND,
    ApiKeyAuthContext,
    AppMarkupPayout,
    BedrockGroupBuyAggregate,
    BedrockGroupBuyPledge,
    BedrockGroupBuyPublicMessage,
    CreditMovement,
    CustomModelMarkupPayout,
    EarningsCashout,
    ReceiptKey,
    RoutablePayoutProfile,
    SessionAuthContext,
    SettleOutboxRow,
    SocialRewardEnrollment,
    TopupFailureEmailClaim,
    TopupFailureEmailUser,
    TopupFailureNotice,
    TypedFinalizeResult,
    UserModelPayout,
    _is_expired,
    apply_topup_failure_email_claim,
    apply_topup_failure_email_release,
    apply_topup_failure_notice,
    apply_topup_session_expired,
    can_claim_topup_failure_notice,
    document_pause_causes,
    format_topup_failure_timestamp,
    merge_gateway_boot,
    owner_workspace_record,
    shard_pause_causes,
    topup_failure_recipient_eligible,
)
from trusted_router.storage_models import decode_auth_record as _auth_record
from trusted_router.storage_operational_analytics import (
    OperationalAnalyticsWriter,
)
from trusted_router.storage_operational_analytics_reads import (
    OperationalAnalyticsReads,
    create_operational_analytics_client,
)
from trusted_router.storage_pool_book_marks import (
    POOL_BOOK_MARK_KIND,
    POOL_ROUNDS_PAUSE_ID,
    POOL_ROUNDS_PAUSE_KIND,
    check_pool_book_id,
    parse_pool_book_mark,
    parse_pool_rounds_pause,
    pool_book_mark_body,
    pool_rounds_pause_body,
)
from trusted_router.storage_user_access import apply_user_block
from trusted_router.trust_ownership import (
    TRUST_OWNER_MUTATION_BUDGET,
    TRUST_REPLICATED_COLUMN_COUNT,
    WorkspaceOwnerLimitExceeded,
    require_owner_trust_budget,
)
from trusted_router.trust_reconciliation import (
    OWNER_INVENTORY_ACCOUNT_ID,
    OWNER_INVENTORY_PROVIDER,
    OWNER_INVENTORY_SOURCE,
)
from trusted_router.trust_tiers import compute_trust_tier, payment_or_grant_event
from trusted_router.types import IdentityVerificationStatus, UsageType
from trusted_router.workspace_billing_gate import GatePass, ungated, workspace_billing_gate

T = TypeVar("T")
log = logging.getLogger(__name__)
_LEASED_REPLAY_MISMATCH_LOCK = threading.Lock()


class _AuthorizationReplay(Exception):
    """Divert a rebuilt authorization into the transaction's replay read."""

    def __init__(self, authorization_id: str) -> None:
        super().__init__(authorization_id)
        self.authorization_id = authorization_id


#: Whole-call budget for the /status.json outbox-lag read. Same 3s as
#: `readiness_check`, and the same rule: a public page degrades rather than
#: waits. See `SpannerStore.operational_analytics_outbox_freshness`.
OUTBOX_FRESHNESS_TIMEOUT_SECONDS = 3.0

#: How old the Spanner poller's heartbeat may be before /status.json stops
#: publishing a lag from it and says `poller_stale` instead. The bound is
#: exclusive: a row committed exactly this many seconds ago is still a
#: reading, one committed any later than that is stale. Age is measured
#: from the row's Spanner commit timestamp (`tr_entities.updated_at`, written
#: as PENDING_COMMIT_TIMESTAMP()), not from the poller's own wall clock in the
#: body. The poller writes at most once per 15s and its idle poll backs off to
#: 30s, so 180s is several missed passes, not one slow one. The bound as seen
#: on /status.json is this PLUS the 60s per-process analytics status cache in
#: routes/public.py (`_merge_analytics_status`). Env override for an incident,
#: never for comfort: raising it widens the window in which a dead poller
#: still reads as a healthy drain.
OUTBOX_HEARTBEAT_MAX_AGE_SECONDS = float(
    os.environ.get("TR_OUTBOX_HEARTBEAT_MAX_AGE_SECONDS", "180")
)


def _is_heartbeat_table_missing(exc: BaseException) -> bool:
    """True only for Spanner's "Table not found: tr_operational_outbox_heartbeat".

    The dedicated heartbeat table is added by a rollout migration
    (scripts/deploy/migrate_operational_outbox_heartbeat.sh); until it exists the
    heartbeat read falls back to the legacy tr_entities row. Anchored the same
    way as `storage_gcp_authorize._is_table_missing`: the table name must come
    AFTER the phrase, so an unrelated "not found" (a session, another table)
    stays an error. Matched on text, not exception class, because Spanner
    reports a missing table in a query as INVALID_ARGUMENT and other paths
    report NOT_FOUND.
    """
    lowered = str(exc).lower()
    return (
        "table not found" in lowered
        and OUTBOX_HEARTBEAT_TABLE in lowered.split("table not found", 1)[1]
    )


def _newest_heartbeat_row(rows: list[Any]) -> tuple[str, Any] | None:
    """Pick the heartbeat to judge from ``(body, updated_at, dedicated)`` rows.

    The newer commit timestamp wins, and the dedicated table wins a tie. Both
    rows are written by the one poller from the same body in the same pass, so
    the newest commit is its latest proof of life whichever table holds it:
    the dedicated row once the poller runs under a database role (the legacy
    row then ages), the legacy row from a poller that predates the dedicated
    table or has been rolled back to one. Preferring the dedicated row
    unconditionally would report a live, rolled-back poller as stale.

    A row whose ``updated_at`` is not a timestamp (impossible for these NOT
    NULL TIMESTAMP columns, but a hand-written row is still a row) ranks below
    every valid one; if it is all there is, it is returned so the caller logs
    it as invalid and reports `poller_stale`.
    """
    if not rows:
        return None
    epoch = dt.datetime.min.replace(tzinfo=dt.UTC)

    def rank(row: Any) -> tuple[bool, dt.datetime, bool]:
        try:
            committed = _heartbeat_commit_time(row[1])
        except ValueError:
            return (False, epoch, bool(row[2]))
        return (True, committed, bool(row[2]))

    newest = max(rows, key=rank)
    return str(newest[0]), newest[1]


def _heartbeat_commit_time(value: object) -> dt.datetime:
    """`tr_entities.updated_at` as an aware UTC datetime; ``ValueError`` otherwise.

    Spanner hands TIMESTAMP back as a tz-aware ``datetime`` subclass. A NULL or
    non-timestamp value is a hand-written or corrupted row, and the caller
    turns the error into `poller_stale` like any other unreadable heartbeat.
    """
    if not isinstance(value, dt.datetime):
        raise ValueError("heartbeat updated_at is not a timestamp")
    return value.replace(tzinfo=dt.UTC) if value.tzinfo is None else value.astimezone(dt.UTC)

_SESSION_AUTH_CONTEXT_SQL = """
    /* auth_session_context */
    WITH resolved_session AS (
      SELECT
        session_record.body AS session_body,
        JSON_VALUE(session_record.body, '$.user_id') AS user_id
      FROM tr_entities AS lookup_record
      JOIN tr_entities AS session_record
        ON session_record.kind='auth_session'
       AND session_record.id=JSON_VALUE(lookup_record.body, '$.session_id')
      WHERE lookup_record.kind='auth_session_lookup'
        AND lookup_record.id=@lookup_hash
    )
    SELECT
      resolved.session_body,
      user_record.body,
      workspace_record.body,
      member_record.body
    FROM resolved_session AS resolved
    LEFT JOIN tr_entities AS user_record
      ON user_record.kind='user' AND user_record.id=resolved.user_id
    LEFT JOIN tr_entities AS member_record
      ON member_record.kind='member'
     AND JSON_VALUE(member_record.body, '$.user_id')=resolved.user_id
     AND member_record.id=CONCAT(JSON_VALUE(member_record.body, '$.workspace_id'), '#', resolved.user_id)
    LEFT JOIN tr_entities AS workspace_record
      ON workspace_record.kind='workspace'
     AND workspace_record.id=JSON_VALUE(member_record.body, '$.workspace_id')
    ORDER BY member_record.id
"""

_API_KEY_AUTH_CONTEXT_SQL = """
    /* api_key_auth_context */
    SELECT key_record.body, workspace_record.body, creator_record.body
    FROM tr_entities AS lookup_record
    JOIN tr_entities AS key_record
      ON key_record.kind='api_key'
     AND key_record.id=JSON_VALUE(lookup_record.body, '$.key_id')
    LEFT JOIN tr_entities AS workspace_record
      ON workspace_record.kind='workspace'
     AND workspace_record.id=JSON_VALUE(key_record.body, '$.workspace_id')
    LEFT JOIN tr_entities AS creator_record
      ON creator_record.kind='user'
     AND creator_record.id=JSON_VALUE(key_record.body, '$.creator_user_id')
    WHERE lookup_record.kind='api_key_lookup'
      AND lookup_record.id=@lookup_hash
"""


# Key, workspace, BYOK and boot share ONE strong snapshot. Rotations and boot
# registration/removal committed after this snapshot take effect next authorize;
# the old separate strong reads could observe them partway through a request.
_GATEWAY_API_KEY_AUTH_CONTEXT_SQL = """
    /* api_key_auth_context_with_byok */
    SELECT key_record.body, workspace_record.body,
      ARRAY(
        SELECT AS STRUCT byok_record.id, byok_record.body
        FROM tr_entities AS byok_record
        WHERE byok_record.kind='byok'
          AND byok_record.id >= CONCAT(JSON_VALUE(key_record.body, '$.workspace_id'), '#')
          AND byok_record.id < CONCAT(JSON_VALUE(key_record.body, '$.workspace_id'), '$')
      ) AS byok_rows,
      boot_record.body
    FROM tr_entities AS lookup_record
    JOIN tr_entities AS key_record
      ON key_record.kind='api_key'
     AND key_record.id=JSON_VALUE(lookup_record.body, '$.key_id')
    LEFT JOIN tr_entities AS workspace_record
      ON workspace_record.kind='workspace'
     AND workspace_record.id=JSON_VALUE(key_record.body, '$.workspace_id')
    LEFT JOIN tr_entities AS boot_record
      ON boot_record.kind='spend_lease_boot'
     AND boot_record.id=@boot_kid
    WHERE lookup_record.kind='api_key_lookup'
      AND lookup_record.id=@lookup_hash
"""


def _parse_iso_timestamp(value: str) -> dt.datetime:
    parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.UTC)
    return parsed.astimezone(dt.UTC)


def _iso_timestamp(value: dt.datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=dt.UTC)
    return value.astimezone(dt.UTC).isoformat().replace("+00:00", "Z")


# Per-page RPC deadline for the deploy-time receipt-key projection backfill.
RECEIPT_KEY_BACKFILL_PAGE_TIMEOUT_SECONDS = 30.0


def _unkept_generation(authorization_id: str) -> StoreUnavailable:
    log.error("zero-reap settle makes no generation that can be kept authorization_id=%s", authorization_id)
    return StoreUnavailable("Zero-reap settle's generation has a number that no row can hold")


class SpannerStore(OperationalAnalyticsReads):
    """Production Spanner store with ClickHouse analytics.

    Spanner owns strongly consistent control-plane state: users, orgs, API
    keys, reservations, credit ledger state, BYOK metadata, and Stripe event
    idempotency. ClickHouse receives bounded analytics through durable Spanner
    outboxes.

    Sibling of `InMemoryStore` rather than subclass — both implement the
    `Store` Protocol. The intentional non-inheritance means a method
    that exists on InMemoryStore but is missing here is a static-typing
    error the moment it's called via `Store`, not a silent runtime
    fallback to in-process dict access in production.
    """

    entity_table = "tr_entities"

    def __init__(
        self,
        *,
        project_id: str,
        spanner_instance_id: str,
        spanner_database_id: str,
        generation_records_enabled: bool = False,
        request_record_write_mode: str = "legacy",
        analytics_outbox_enabled: bool = False,
        operational_analytics_outbox_enabled: bool = False,
        operational_analytics_sink: str = "outbox",
        operational_analytics_clickhouse_write_user: str = "tr",
        operational_analytics_clickhouse_write_password: str = "",
        operational_analytics_clickhouse_url: str = "",
        operational_analytics_clickhouse_user: str = "tr_control_read",
        operational_analytics_clickhouse_password: str = "",
        operational_analytics_clickhouse_database: str = "tr",
        max_workspaces_per_owner: int = 25,
        trust_settings: Any = None,
        trust_qualifying_providers: frozenset[str] = frozenset({"stripe", "x402"}),
        trust_tier3_min_days: int = 30,
        trust_tier3_min_paid_microdollars: int = 50_000_000,
    ) -> None:
        if not spanner_instance_id or not spanner_database_id:
            raise ValueError("Spanner instance and database IDs are required")
        if request_record_write_mode not in {"legacy", "typed"}:
            raise ValueError("request_record_write_mode must be 'legacy' or 'typed'")
        self.request_record_write_mode = request_record_write_mode
        self.max_workspaces_per_owner = int(max_workspaces_per_owner)
        self.trust_settings = trust_settings
        self.trust_qualifying_providers = trust_qualifying_providers
        self.trust_tier3_min_days = int(trust_tier3_min_days)
        self.trust_tier3_min_paid_microdollars = int(
            trust_tier3_min_paid_microdollars
        )
        self._generation_records_enabled = generation_records_enabled
        self._operational_analytics = create_operational_analytics_client(
            url=operational_analytics_clickhouse_url,
            user=operational_analytics_clickhouse_user,
            password=operational_analytics_clickhouse_password,
            database=operational_analytics_clickhouse_database,
        )
        try:
            from google.cloud import spanner
            from google.cloud.spanner_v1 import FixedSizePool, param_types
            from google.cloud.spanner_v1.database import Database
        except ImportError as exc:  # pragma: no cover - exercised in prod image.
            raise RuntimeError("Install google-cloud-spanner for persistent GCP storage") from exc

        # GCP credential bootstrap. On GCP (Cloud Run / GCE) the default ADC
        # chain finds the runtime SA automatically and `credentials=None` is
        # correct. Local tests or one-off admin jobs may still provide
        # `GCP_SERVICE_ACCOUNT_KEY_JSON`; we parse it once and pass it to every
        # GCP client explicitly.
        credentials = None
        sa_json = os.environ.get("GCP_SERVICE_ACCOUNT_KEY_JSON", "").strip()
        if sa_json:
            try:
                from google.oauth2 import service_account
            except ImportError as exc:  # pragma: no cover
                raise RuntimeError("Install google-auth for SA-key auth") from exc
            try:
                info = json.loads(sa_json)
            except json.JSONDecodeError as exc:
                raise RuntimeError(
                    "GCP_SERVICE_ACCOUNT_KEY_JSON is set but not valid JSON"
                ) from exc
            credentials = service_account.Credentials.from_service_account_info(info)

        self._spanner = spanner
        self._param_types = param_types
        # Bounded session pool. The SDK default is FixedSizePool(size=10),
        # which preallocates ten gRPC sessions on first use — ~5-8 MB each
        # = 50-80 MB of resident memory per Cloud Run instance. Our
        # The production service admits eight small billing calls per instance.
        # Match that ceiling so a burst queues on Spanner itself only when the
        # database is saturated, not because this process preallocated too few
        # sessions. Deploys pin the value explicitly; eight remains a safe
        # standalone default under the 2 GiB container limit.
        pool_size = int(os.environ.get("TR_SPANNER_POOL_SIZE", "8"))
        instance = spanner.Client(
            project=project_id,
            credentials=credentials,
            disable_builtin_metrics=True,
        ).instance(spanner_instance_id)
        pool = FixedSizePool(size=pool_size)
        # What instance.database() does, in two steps. A FixedSizePool fills
        # itself when bound, through the first client database.spanner_api
        # builds, so the failover client has to be in place before the bind.
        # If the bind fails on it, the bind is retried on the SDK's own client.
        # The deadlines wrap whichever client is left, and the watch observes it.
        self._database = Database(spanner_database_id, instance, pool=pool)
        install_spanner_channel_failover(self._database, enabled=channel_failover_enabled())
        bind_session_pool(self._database, pool)
        configure_spanner_rpc_deadlines(self._database)
        watch_spanner_transport(self._database)
        # Composed feature stores. Each owns its own logic and is importable
        # on its own — keeps the core SpannerStore body focused on
        # identity + credit ledger. Mirrors the InMemoryStore pattern.

        from trusted_router.storage_gcp_authorize import ExhaustedKeyCache

        self._lifetime_cap_exhausted_keys = ExhaustedKeyCache()
        # Workspaces whose last authorize found no credit headroom; see
        # credit_exhaustion_precheck. Each hit is rechecked on a snapshot.
        self._insufficient_credit_workspaces = ExhaustedKeyCache()
        self._credit_shard_counts = CreditShardCountCache(
            ttl_seconds=float(os.environ.get("TR_CREDIT_SHARD_COUNT_CACHE_SECONDS", "60")),
            max_entries=int(os.environ.get("TR_CREDIT_SHARD_COUNT_CACHE_ENTRIES", "10000")),
        )
        self._rebalance_last_attempt: dict[str, float] = {}
        self._rebalance_last_attempt_lock = threading.Lock()
        self.leased_replay_reservation_mismatches = 0
        io = SpannerIO(
            database=self._database,
            spanner_module=self._spanner,
            param_types=self._param_types,
            write_entity_batch=self._write_entity_batch,
            read_entity_tx=self._read_entity_tx,
            write_entity_tx=self._write_entity_tx,
            write_entity=self._write_entity,
            read_entity=self._read_entity,
            list_entities=self._list_entities,
            delete_entities=self._delete_entities,
            delete_entities_tx=self._delete_entities_tx,
        )
        self.api_keys = SpannerApiKeys(io)
        self.acquisition_store = SpannerAcquisitionAttribution(io)
        self.bedrock_group_buy_store = SpannerBedrockGroupBuy(io)
        self._operational_analytics_outbox: OperationalAnalyticsWriter | None
        if operational_analytics_sink == "direct":
            # Telemetry stops touching Spanner entirely: canonical rows go
            # straight to ClickHouse from a bounded in-process buffer. The
            # sink duck-types the outbox writer, so every enqueue site below
            # is unchanged. See operational_analytics_direct.py for why.
            from trusted_router.operational_analytics_direct import (
                DirectOperationalAnalyticsSink,
            )

            self._operational_analytics_outbox = DirectOperationalAnalyticsSink(
                url=operational_analytics_clickhouse_url,
                database=operational_analytics_clickhouse_database,
                user=operational_analytics_clickhouse_write_user,
                password=operational_analytics_clickhouse_write_password,
            )
        else:
            self._operational_analytics_outbox = (
                SpannerOperationalAnalyticsOutbox(self._database, self._param_types)
                if operational_analytics_outbox_enabled
                else None
            )
        self.generation_store = SpannerGenerations(
            io,
            param_types=self._param_types,
            generation_records_enabled=generation_records_enabled,
            add_usage_to_key=self.api_keys.add_usage,
            analytics_outbox=(
                SpannerAnalyticsOutbox(self._database, self._param_types)
                if analytics_outbox_enabled
                else None
            ),
            operational_analytics_outbox=self._operational_analytics_outbox,
        )
        self.byok_store = SpannerByok(io)
        self.custom_model_store = SpannerCustomModels(io)
        self.user_model_store = SpannerUserProvidedModels(io)
        self.broadcast_store = SpannerBroadcastDestinations(io)
        self.video_job_store = SpannerVideoJobs(io)
        self.design_jobs = spanner_design_jobs(io)
        # Durable settle outbox (docs/design/durable-settle-outbox.md). Native
        # table, so it takes the raw database + param_types like the counter DML
        # rather than the entity IO. Dormant until settle_outbox_enabled + the
        # later increments wire enqueue/drain/reaper-guard to it.
        self.settle_outbox = SpannerSettleOutbox(
            self._database, self._param_types,
            async_fence=bool(getattr(self.trust_settings, "async_settle_protection", False)),
        )
        self.auth_session_store = SpannerAuthSessions(io)
        self.oauth_code_store = SpannerOAuthCodes(io)
        self.oauth_app_store = SpannerOAuthApps(io)
        self.rate_limit_store = SpannerRateLimits(io)
        self.wallet_challenges = SpannerWalletChallenges(io)
        self.verification_tokens = SpannerVerificationTokens(io)
        self.email_blocks = SpannerEmailBlocks(io)

    def readiness_check(self) -> None:
        """Verify the strongly consistent billing store within a hard deadline."""

        # This is the billing-store health signal, not a display value: keep it
        # strong so readiness cannot be certified from an older database view.
        with self._database.snapshot() as snapshot:
            list(
                snapshot.execute_sql(
                    "SELECT 1 FROM tr_credit_balance LIMIT 1",
                    timeout=3.0,
                )
            )

    def reset(self) -> None:
        raise RuntimeError("refusing to reset production Spanner store")

    def create_acquisition_attribution(self, record: AcquisitionAttribution) -> bool:
        return self.acquisition_store.create(record)

    def get_acquisition_attribution(self, workspace_id: str) -> AcquisitionAttribution | None:
        return self.acquisition_store.get(workspace_id)

    def claim_acquisition_milestones(
        self,
        workspace_id: str,
        milestones: list[str],
        *,
        occurred_at: str,
    ) -> tuple[AcquisitionAttribution | None, list[str]]:
        return self.acquisition_store.claim_milestones(
            workspace_id,
            milestones,
            occurred_at=occurred_at,
        )

    def record_acquisition_purchase(
        self,
        workspace_id: str,
        *,
        amount_microdollars: int,
        occurred_at: str,
    ) -> AcquisitionAttribution | None:
        return self.acquisition_store.record_purchase(
            workspace_id,
            amount_microdollars=amount_microdollars,
            occurred_at=occurred_at,
        )

    def repair_google_ads_delivery_queue(self, *, since: str, limit: int) -> int:
        return self.acquisition_store.repair_google_ads_delivery_queue(
            since=since,
            limit=limit,
        )

    def purge_expired_google_ads_click_ids(self, *, before: str, limit: int) -> int:
        return self.acquisition_store.purge_expired_google_ads_click_ids(
            before=before,
            limit=limit,
        )

    def claim_google_ads_deliveries(
        self,
        *,
        limit: int,
        lease_seconds: int,
    ) -> list[GoogleAdsConversion]:
        return self.acquisition_store.claim_google_ads_deliveries(
            limit=limit,
            lease_seconds=lease_seconds,
        )

    def mark_google_ads_delivery_submitted(
        self,
        *,
        order_id: str,
        occurred_at: str,
        lease_owner: str,
        request_id: str,
    ) -> GoogleAdsConversion | None:
        return self.acquisition_store.mark_google_ads_delivery_submitted(
            order_id=order_id,
            occurred_at=occurred_at,
            lease_owner=lease_owner,
            request_id=request_id,
        )

    def mark_google_ads_delivery_failed(
        self,
        *,
        order_id: str,
        occurred_at: str,
        lease_owner: str,
        error: str,
        retryable: bool,
        max_attempts: int,
    ) -> GoogleAdsConversion | None:
        return self.acquisition_store.mark_google_ads_delivery_failed(
            order_id=order_id,
            occurred_at=occurred_at,
            lease_owner=lease_owner,
            error=error,
            retryable=retryable,
            max_attempts=max_attempts,
        )

    def list_activation_reminders(self, *, limit: int = 100) -> list[ActivationReminderTask]:
        return self.acquisition_store.list_reminders(limit=limit)

    def delete_activation_reminders(self, reminder_ids: list[str]) -> None:
        self.acquisition_store.delete_reminders(reminder_ids)

    def claim_activation_reminder(
        self,
        workspace_id: str,
        stage: str,
        *,
        occurred_at: str,
    ) -> tuple[AcquisitionAttribution | None, bool]:
        return self.acquisition_store.claim_reminder(
            workspace_id,
            stage,
            occurred_at=occurred_at,
        )

    def upsert_bedrock_group_buy_pledge(
        self, pledge: BedrockGroupBuyPledge
    ) -> BedrockGroupBuyPledge:
        return self.bedrock_group_buy_store.upsert(pledge)

    def get_bedrock_group_buy_pledge(self, user_id: str) -> BedrockGroupBuyPledge | None:
        return self.bedrock_group_buy_store.get(user_id)

    def withdraw_bedrock_group_buy_pledge(self, user_id: str) -> bool:
        return self.bedrock_group_buy_store.withdraw(user_id)

    def bedrock_group_buy_aggregate(self) -> BedrockGroupBuyAggregate:
        return self.bedrock_group_buy_store.aggregate()

    def list_bedrock_group_buy_public_messages(
        self, *, limit: int = 50
    ) -> list[BedrockGroupBuyPublicMessage]:
        return self.bedrock_group_buy_store.list_public_messages(limit=limit)

    def list_bedrock_group_buy_private_pledges(
        self, *, limit: int = 1000
    ) -> list[BedrockGroupBuyPledge]:
        return self.bedrock_group_buy_store.list_private_pledges(limit=limit)

    def get_social_reward_enrollment(self, user_id: str) -> SocialRewardEnrollment | None:
        return self._read_entity("social_reward_enrollment", user_id, SocialRewardEnrollment)

    def dismiss_social_rewards(self, user_id: str) -> bool:
        def txn(transaction: Any) -> bool:
            record = self._read_entity_tx(
                transaction, "social_reward_enrollment", user_id, SocialRewardEnrollment
            )
            if record is None or record.dismissed:
                return False
            record.dismissed = True
            self._write_entity_tx(transaction, "social_reward_enrollment", user_id, record)
            return True

        return self._run_in_transaction(txn)

    def mark_social_reward_first_call(self, user_id: str) -> bool:
        def txn(transaction: Any) -> bool:
            record = self._read_entity_tx(
                transaction, "social_reward_enrollment", user_id, SocialRewardEnrollment
            )
            if record is None or record.first_call_complete:
                return False
            record.first_call_complete = True
            self._write_entity_tx(transaction, "social_reward_enrollment", user_id, record)
            return True

        return self._run_in_transaction(txn)

    def has_credit_grant(self, workspace_id: str, event_id: str) -> bool:
        with self._database.snapshot() as snapshot:
            rows = list(
                snapshot.execute_sql(
                    "SELECT kind FROM tr_trust_event WHERE workspace_id=@workspace_id "
                    "AND event_id=@event_id",
                    params={"workspace_id": workspace_id, "event_id": event_id},
                    param_types={
                        "workspace_id": self._param_types.STRING,
                        "event_id": self._param_types.STRING,
                    },
                )
            )
        return bool(rows and rows[0][0] == "grant")

    def ensure_user(
        self,
        user_id: str,
        email: str | None = None,
        *,
        trial_credit_microdollars: int | None = None,
        email_verified: bool = False,
        social_rewards_issuer: str | None = None,
        credit_domain_limit: int | None = None,
    ) -> User:
        if social_rewards_issuer is not None and (
            not social_rewards_issuer.strip()
            or not 0 < (trial_credit_microdollars or 0) <= DEFAULT_SIGNUP_CREDIT_MICRODOLLARS
        ):
            raise ValueError("social rewards enrollment requires an eligible ordinary signup grant")
        normalized_email = _normalize_email(email or user_id)

        def txn(transaction: Any) -> User:
            existing = self._read_entity_tx(transaction, "email_user", normalized_email, dict)
            if existing is not None:
                user = self._read_entity_tx(transaction, "user", existing["user_id"], User)
                if user is not None:
                    return user

            trial_credit = trial_credit_microdollars
            rewards_issuer = social_rewards_issuer
            if credit_domain_limit is not None and trial_credit:
                # Read and written in this transaction, so concurrent signups on
                # one domain serialize on the counter row.
                domain = email_domain(normalized_email)
                counter = self._read_entity_tx(
                    transaction, SIGNUP_CREDIT_DOMAIN_KIND, domain, dict
                )
                granted = int(counter["count"]) if counter else 0
                if granted >= credit_domain_limit:
                    trial_credit = 0
                    rewards_issuer = None
                else:
                    self._write_entity_tx(
                        transaction, SIGNUP_CREDIT_DOMAIN_KIND, domain, {"count": granted + 1}
                    )
            new_user = User(
                id=str(uuid.uuid4()),
                email=normalized_email,
                email_verified=email_verified,
                owner_workspace_count=1,
            )
            workspace = Workspace(
                id=str(uuid.uuid4()),
                name="Personal Workspace",
                owner_user_id=new_user.id,
            )
            member = Member(workspace_id=workspace.id, user_id=new_user.id, role="owner")
            initial_total = 0 if trial_credit is None else trial_credit
            credit = CreditAccount(
                workspace_id=workspace.id,
                shard_count=DEFAULT_NEW_BILLING_SHARDS,
            )
            self._write_entity_tx(transaction, "user", new_user.id, new_user)
            self._write_entity_tx(
                transaction, "email_user", normalized_email, {"user_id": new_user.id}
            )
            self._write_entity_tx(transaction, "workspace", workspace.id, workspace)
            self._write_entity_tx(
                transaction, "member", _member_id(workspace.id, new_user.id), member
            )
            self._write_entity_tx(transaction, "credit", workspace.id, credit)
            self._seed_credit_balance_on_create(
                transaction,
                workspace.id,
                initial_total,
                shard_count=credit.shard_count,
            )
            self._insert_owner_inventory_tx(transaction, new_user.id, workspace.id)
            if rewards_issuer is not None:
                self._write_entity_tx(
                    transaction, "social_reward_enrollment", new_user.id,
                    SocialRewardEnrollment(new_user.id, workspace.id, rewards_issuer),
                )
            return new_user

        return self._run_in_transaction(txn)

    def grant_provider_access(
        self,
        user_id: str,
        provider: str,
        *,
        role: str = "viewer",
    ) -> ProviderAccessGrant:
        normalized_provider = normalize_provider_access_slug(provider)
        grant = ProviderAccessGrant(
            user_id=user_id,
            provider=normalized_provider,
            role=normalize_provider_access_role(role),
        )
        if self.get_user(user_id) is None:
            raise ValueError("user does not exist")
        self._write_entity(
            "provider_access",
            f"{user_id}#{normalized_provider}",
            grant,
        )
        return grant

    def list_provider_access_for_user(self, user_id: str) -> list[ProviderAccessGrant]:
        return self._list_entities(
            "provider_access",
            cls=ProviderAccessGrant,
            prefix=f"{user_id}#",
        )

    def list_provider_access_for_provider(self, provider: str) -> list[ProviderAccessGrant]:
        """List every portal access grant for one provider, ordered by user id.

        Reads the rows of one ``kind`` (the leading column of ``tr_entities``'s
        primary key), of which there is one per person with portal access.
        """
        slug = normalize_provider_access_slug(provider)
        grants = self._list_entities(
            "provider_access",
            cls=ProviderAccessGrant,
            suffix=f"#{slug}",
        )
        return sorted(
            (grant for grant in grants if grant.provider == slug),
            key=lambda grant: grant.user_id,
        )

    def revoke_provider_access(self, user_id: str, provider: str) -> bool:
        normalized_provider = normalize_provider_access_slug(provider)
        entity_id = f"{user_id}#{normalized_provider}"
        if self._read_entity("provider_access", entity_id, ProviderAccessGrant) is None:
            return False
        self._delete_entities("provider_access", [entity_id])
        return True

    def signup(
        self,
        *,
        email: str,
        workspace_name: str | None = None,
        trial_credit_microdollars: int = DEFAULT_SIGNUP_CREDIT_MICRODOLLARS,
        email_verified: bool = False,
        social_rewards_issuer: str | None = None,
        credit_domain_limit: int | None = None,
    ) -> SignupResult | None:
        if self.find_user_by_email(email) is not None:
            return None
        user = self.ensure_user(
            email,
            email=email,
            trial_credit_microdollars=trial_credit_microdollars,
            email_verified=email_verified,
            social_rewards_issuer=social_rewards_issuer,
            credit_domain_limit=credit_domain_limit,
        )
        workspace = self.list_workspaces_for_user(user.id)[0]
        if workspace_name:
            # A concurrent workspace claim must survive a delayed signup.
            workspace_id = workspace.id

            def rename(transaction: Any) -> Workspace:
                current = self._read_entity_tx(transaction, "workspace", workspace_id, Workspace)
                if (current is None or current.id != workspace_id or current.owner_user_id != user.id
                        or current.deleted or batch_marked(current)):
                    raise ValueError("Workspace is unavailable")
                current.name = workspace_name
                self._write_entity_tx(transaction, "workspace", workspace_id, current)
                return current

            workspace = self._run_in_transaction(rename)
        raw_key, api_key = self.create_api_key(
            workspace_id=workspace.id,
            name="Signup key",
            creator_user_id=user.id,
            management=True,
        )
        from trusted_router.typed_balance import live_credit_summary

        summary = live_credit_summary(workspace.id, store=self)
        return SignupResult(
            user=user,
            workspace=workspace,
            raw_key=raw_key,
            api_key=api_key,
            trial_credit_microdollars=summary["total_credits"] if summary else 0,
        )

    def _seed_credit_balance_on_create(
        self,
        writer: Any,
        workspace_id: str,
        initial_total_micro: int,
        *,
        shard_count: int,
    ) -> None:
        writer.insert_or_update(
            table=CREDIT_BALANCE_TABLE,
            columns=CREDIT_BALANCE_COLUMNS,
            values=credit_balance_seed_rows(
                workspace_id,
                initial_total_micro,
                self._spanner.COMMIT_TIMESTAMP,
                shard_count=shard_count,
            ),
        )
        if initial_total_micro > 0:
            recorded_at = dt.datetime.now(dt.UTC)
            event = payment_or_grant_event(
                workspace_id,
                f"provisioning:{workspace_id}",
                initial_total_micro,
                CreditProvenance("provisioning", "system", None, recorded_at),
                recorded_at=recorded_at,
            )
            writer.insert_or_update(
                table="tr_trust_event",
                columns=TRUST_EVENT_COLUMNS,
                values=[trust_event_row(event)],
            )

    def _owner_workspace_ids_tx(self, transaction: Any, owner_user_id: str) -> list[str]:
        return [
            str(row[0])
            for row in transaction.execute_sql(
                "SELECT workspace_id FROM tr_owner_workspace "
                "WHERE owner_user_id=@owner ORDER BY workspace_id",
                params={"owner": owner_user_id},
                param_types={"owner": self._param_types.STRING},
            )
        ]

    def _owner_shard_counts_tx(
        self, transaction: Any, owner_user_id: str
    ) -> tuple[list[str], list[int]]:
        workspace_ids = self._owner_workspace_ids_tx(transaction, owner_user_id)
        counts: list[int] = []
        for workspace_id in workspace_ids:
            account = self._read_entity_tx(transaction, "credit", workspace_id, CreditAccount)
            if account is None:
                raise RuntimeError("owner inventory references a missing credit account")
            counts.append(credit_shard_count(account))
        return workspace_ids, counts

    def _require_owner_growth_tx(
        self,
        transaction: Any,
        owner_user_id: str,
        *,
        added_shards: int,
        enforce_count: bool,
    ) -> tuple[list[str], User | None]:
        workspace_ids, shard_counts = self._owner_shard_counts_tx(
            transaction, owner_user_id
        )
        if enforce_count and len(workspace_ids) >= self.max_workspaces_per_owner:
            raise WorkspaceOwnerLimitExceeded(
                "owner has reached TR_MAX_WORKSPACES_PER_OWNER"
            )
        require_owner_trust_budget([*shard_counts, added_shards])
        owner = self._read_entity_tx(transaction, "user", owner_user_id, User)
        if owner is not None and owner.disabled:
            raise ValueError("account_closed")
        return workspace_ids, owner

    def _insert_owner_inventory_tx(
        self, transaction: Any, owner_user_id: str, workspace_id: str
    ) -> None:
        transaction.insert_or_update(
            table="tr_owner_workspace",
            columns=("owner_user_id", "workspace_id"),
            values=[(owner_user_id, workspace_id)],
        )

    # Auth sessions delegate to storage_gcp_auth_sessions.SpannerAuthSessions.
    def create_auth_session(
        self,
        *,
        user_id: str,
        provider: str,
        label: str,
        ttl_seconds: int,
        workspace_id: str | None = None,
        state: str = "active",
    ) -> tuple[str, AuthSession]:
        return self.auth_session_store.create(
            user_id=user_id,
            provider=provider,
            label=label,
            ttl_seconds=ttl_seconds,
            workspace_id=workspace_id,
            state=state,
        )

    def upgrade_auth_session(self, raw_token: str, *, state: str) -> AuthSession | None:
        return self.auth_session_store.upgrade(raw_token, state=state)

    def set_auth_session_workspace(self, raw_token: str, workspace_id: str) -> AuthSession | None:
        return self.auth_session_store.set_workspace(raw_token, workspace_id)

    def get_auth_session_by_raw(self, raw_token: str) -> AuthSession | None:
        session = self.auth_session_store.get_by_raw(raw_token)
        user = self.get_user(session.user_id) if session else None
        return session if user and not user.disabled else None

    def delete_auth_session_by_raw(self, raw_token: str) -> bool:
        return self.auth_session_store.delete_by_raw(raw_token)

    def session_auth_context(
        self,
        raw_token: str,
        *,
        requested_workspace_id: str | None = None,
    ) -> SessionAuthContext | None:
        """Resolve session, user, workspaces, and selected role in one RPC.

        This is deliberately a strong read: session invalidation and membership
        removal are authorization changes and must be visible on the next
        request.  A cache or bounded-staleness read would extend access.
        """
        lookup_hash = lookup_hash_api_key(raw_token)
        with self._database.snapshot() as snapshot:
            rows = list(
                snapshot.execute_sql(
                    _SESSION_AUTH_CONTEXT_SQL,
                    params={"lookup_hash": lookup_hash},
                    param_types={"lookup_hash": self._param_types.STRING},
                )
            )
        if not rows:
            return None

        session = _auth_record(str(rows[0][0]), AuthSession)
        if _is_expired(session.expires_at):
            # Preserve get_auth_session_by_raw's expired-record cleanup.  The
            # valid-request path above remains exactly one read RPC.
            with self._database.batch() as batch:
                batch.delete(
                    self.entity_table,
                    self._spanner.KeySet(
                        keys=[
                            ("auth_session", session.hash),
                            ("auth_session_lookup", lookup_hash),
                        ]
                    ),
                )
            return None
        if not verify_api_key(raw_token, session.salt, session.secret_hash):
            return None

        user = _auth_record(str(rows[0][1]), User) if rows[0][1] is not None else None
        memberships: list[tuple[Member, Workspace]] = []
        for _session_body, _user_body, workspace_body, member_body in rows:
            if workspace_body is None or member_body is None:
                continue
            member = _auth_record(str(member_body), Member)
            workspace = _auth_record(str(workspace_body), Workspace)
            memberships.append((member, workspace))
        return build_session_auth_context(
            session=session,
            user=user,
            memberships=memberships,
            requested_workspace_id=requested_workspace_id,
        )

    def create_workspace(
        self,
        owner_user_id: str,
        name: str,
        *,
        trial_credit_microdollars: int | None = None,
    ) -> Workspace:
        workspace = Workspace(id=str(uuid.uuid4()), name=name, owner_user_id=owner_user_id)
        member = Member(workspace_id=workspace.id, user_id=owner_user_id, role="owner")
        # Account creation passes the configured starter amount explicitly.
        # Secondary workspaces omit it and therefore start at zero.
        initial_total = 0 if trial_credit_microdollars is None else trial_credit_microdollars
        credit = CreditAccount(
            workspace_id=workspace.id,
            shard_count=DEFAULT_NEW_BILLING_SHARDS,
        )
        def txn(transaction: Any) -> Workspace:
            owned, owner = self._require_owner_growth_tx(
                transaction,
                owner_user_id,
                added_shards=credit.shard_count,
                enforce_count=True,
            )
            self._write_entity_tx(transaction, "workspace", workspace.id, workspace)
            self._write_entity_tx(
                transaction, "member", _member_id(workspace.id, owner_user_id), member
            )
            self._write_entity_tx(transaction, "credit", workspace.id, credit)
            self._seed_credit_balance_on_create(
                transaction,
                workspace.id,
                initial_total,
                shard_count=credit.shard_count,
            )
            self._insert_owner_inventory_tx(transaction, owner_user_id, workspace.id)
            if owner is not None:
                owner.owner_workspace_count = len(owned) + 1
                self._write_entity_tx(transaction, "user", owner.id, owner)
            return workspace

        return self._run_in_transaction(txn)

    def list_workspaces_for_user(self, user_id: str) -> list[Workspace]:
        members = self._list_entities("member", suffix=f"#{user_id}", cls=Member)
        workspaces: list[Workspace] = []
        for member in members:
            if not member.role:
                continue
            workspace = self.get_workspace(member.workspace_id)
            if workspace is not None:
                workspaces.append(workspace)
        return workspaces

    def get_workspace(self, workspace_id: str) -> Workspace | None:
        workspace = self._read_entity("workspace", workspace_id, Workspace)
        if workspace is None or workspace.deleted:
            return None
        return workspace

    def get_workspace_for_owner_check(self, workspace_id: str) -> Workspace | None:
        return owner_workspace_record(self._read_entity("workspace", workspace_id, Workspace))

    def update_workspace(
        self,
        workspace_id: str,
        *,
        name: str | None = None,
        deleted: bool | None = None,
        billing_paused: bool | None = None,
        billing_pause_reason: str | None = None,
        origin_policy: str | None = None,
    ) -> Workspace | None:
        return self._run_in_transaction(lambda transaction: self._update_workspace_tx(
            transaction, workspace_id, name=name, deleted=deleted, origin_policy=origin_policy,
            billing_paused=billing_paused, billing_pause_reason=billing_pause_reason,
        ))

    def _update_workspace_tx(
        self, transaction: Any, workspace_id: str, *, name: str | None = None,
        deleted: bool | None = None, billing_paused: bool | None = None,
        billing_pause_reason: str | None = None,
        origin_policy: str | None = None,
    ) -> Workspace | None:
        workspace = self._read_entity_tx(transaction, "workspace", workspace_id, Workspace)
        if workspace is None:
            return None
        owner: User | None = None
        account: CreditAccount | None = None
        owned: list[str] = []
        if deleted is not None and deleted != workspace.deleted:
            account = self._read_entity_tx(
                transaction, "credit", workspace_id, CreditAccount
            )
            if account is None:
                raise RuntimeError("workspace is missing its credit account")
            if deleted:
                owned = self._owner_workspace_ids_tx(
                    transaction, workspace.owner_user_id
                )
                owner = self._read_entity_tx(
                    transaction, "user", workspace.owner_user_id, User
                )
                transaction.delete(
                    "tr_owner_workspace",
                    self._spanner.KeySet(
                        keys=[(workspace.owner_user_id, workspace_id)]
                    ),
                )
                now = dt.datetime.now(dt.UTC)
                shard_rows = list(
                    transaction.execute_sql(
                        "SELECT shard, trust_latched_at FROM tr_credit_balance "
                        "WHERE workspace_id=@pk AND shard>=0 AND shard<@shard_count "
                        "ORDER BY shard",
                        params={
                            "pk": workspace_id,
                            "shard_count": credit_shard_count(account),
                        },
                        param_types={
                            "pk": self._param_types.STRING,
                            "shard_count": self._param_types.INT64,
                        },
                    )
                )
                if len(shard_rows) != credit_shard_count(account):
                    raise RuntimeError(
                        "configured tr_credit_balance shard set is incomplete"
                    )
                transaction.insert_or_update(
                    table=CREDIT_BALANCE_TABLE,
                    columns=(
                        "workspace_id",
                        "shard",
                        "trust_tier",
                        "trust_latched_at",
                    ),
                    values=[
                        (workspace_id, int(shard), 0, latched_at or now)
                        for shard, latched_at in shard_rows
                    ],
                )
            else:
                owned, owner = self._require_owner_growth_tx(
                    transaction,
                    workspace.owner_user_id,
                    added_shards=credit_shard_count(account),
                    enforce_count=True,
                )
                self._insert_owner_inventory_tx(
                    transaction, workspace.owner_user_id, workspace_id
                )
        if name is not None:
            workspace.name = name
        if origin_policy is not None:
            workspace.origin_policy = origin_policy
        if deleted is not None:
            workspace.deleted = deleted
        if billing_paused is not None:
            causes = set(workspace.billing_pause_causes)
            if billing_paused:
                causes.add("migration")
            else:
                causes.discard("migration")
            workspace.billing_pause_causes = sorted(causes)
            workspace.billing_paused = bool(causes)
        if billing_pause_reason is not None:
            workspace.billing_pause_reason = billing_pause_reason
        if owner is not None and deleted is not None:
            owner.owner_workspace_count = (
                max(0, len(owned) - 1) if deleted else len(owned) + 1
            )
            self._write_entity_tx(transaction, "user", owner.id, owner)
        self._write_entity_tx(transaction, "workspace", workspace.id, workspace)
        return None if workspace.deleted else workspace

    def transfer_workspace_ownership(
        self, workspace_id: str, new_owner_user_id: str
    ) -> Workspace:
        def txn(transaction: Any) -> Workspace:
            workspace = self._read_entity_tx(
                transaction, "workspace", workspace_id, Workspace
            )
            account = self._read_entity_tx(
                transaction, "credit", workspace_id, CreditAccount
            )
            if workspace is None or workspace.deleted or account is None:
                raise ValueError("workspace_not_found")
            old_owner_user_id = workspace.owner_user_id
            if old_owner_user_id == new_owner_user_id:
                return workspace
            new_owned, new_owner = self._require_owner_growth_tx(
                transaction,
                new_owner_user_id,
                added_shards=credit_shard_count(account),
                enforce_count=True,
            )
            old_owned = self._owner_workspace_ids_tx(transaction, old_owner_user_id)
            old_owner = self._read_entity_tx(
                transaction, "user", old_owner_user_id, User
            )
            transaction.delete(
                "tr_owner_workspace",
                self._spanner.KeySet(keys=[(old_owner_user_id, workspace_id)]),
            )
            self._insert_owner_inventory_tx(
                transaction, new_owner_user_id, workspace_id
            )
            workspace.owner_user_id = new_owner_user_id
            self._write_entity_tx(transaction, "workspace", workspace_id, workspace)
            old_member = self._read_entity_tx(
                transaction,
                "member",
                _member_id(workspace_id, old_owner_user_id),
                Member,
            )
            if old_member is not None:
                old_member.role = "admin"
                self._write_entity_tx(
                    transaction,
                    "member",
                    _member_id(workspace_id, old_owner_user_id),
                    old_member,
                )
            self._write_entity_tx(
                transaction,
                "member",
                _member_id(workspace_id, new_owner_user_id),
                Member(
                    workspace_id=workspace_id,
                    user_id=new_owner_user_id,
                    role="owner",
                ),
            )
            if old_owner is not None:
                old_owner.owner_workspace_count = max(0, len(old_owned) - 1)
                self._write_entity_tx(transaction, "user", old_owner.id, old_owner)
            if new_owner is not None:
                new_owner.owner_workspace_count = len(new_owned) + 1
                self._write_entity_tx(transaction, "user", new_owner.id, new_owner)
            return workspace

        return self._run_in_transaction(txn)

    def _workspace_trust_events_tx(
        self, transaction: Any, workspace_id: str, *, limit: int | None = None,
    ) -> list[TrustEvent]:
        params: dict[str, Any] = {"pk": workspace_id}
        types = {"pk": self._param_types.STRING}
        if limit is not None:
            params["limit"] = limit
            types["limit"] = self._param_types.INT64
        rows = transaction.execute_sql(
            "SELECT " + ", ".join(TRUST_EVENT_COLUMNS) + " FROM tr_trust_event "  # noqa: S608
            "WHERE workspace_id=@pk" + (" LIMIT @limit" if limit is not None else ""),
            params=params,
            param_types=types,
        )
        return [TrustEvent(*row) for row in rows]

    def list_workspace_trust_events(self, workspace_id: str, *, limit: int) -> list[TrustEvent]:
        with self._database.snapshot() as snapshot:
            return self._workspace_trust_events_tx(snapshot, workspace_id, limit=limit)

    def set_workspace_trust_override(
        self,
        workspace_id: str,
        *,
        tier: int,
        identity_bypass: bool,
        operator_identity: str,
        reason: str,
    ) -> TrustOverride:
        if isinstance(tier, bool) or not 0 <= int(tier) <= 3:
            raise ValueError("trust override tier must be between 0 and 3")
        if not operator_identity.strip() or not reason.strip():
            raise ValueError("operator identity and reason are required")

        def txn(transaction: Any) -> TrustOverride:
            workspace = self._read_entity_tx(
                transaction, "workspace", workspace_id, Workspace
            )
            account = self._read_entity_tx(
                transaction, "credit", workspace_id, CreditAccount
            )
            if workspace is None or workspace.deleted or account is None:
                raise ValueError("workspace_not_found")
            owner = self._read_entity_tx(
                transaction, "user", workspace.owner_user_id, User
            )
            shard_count = credit_shard_count(account)
            shard_rows = list(
                transaction.execute_sql(
                    "SELECT shard, trust_latched_at FROM tr_credit_balance "
                    "WHERE workspace_id=@pk AND shard>=0 AND shard<@shard_count "
                    "ORDER BY shard",
                    params={"pk": workspace_id, "shard_count": shard_count},
                    param_types={
                        "pk": self._param_types.STRING,
                        "shard_count": self._param_types.INT64,
                    },
                )
            )
            if [int(row[0]) for row in shard_rows] != list(range(shard_count)):
                raise RuntimeError("configured tr_credit_balance shard set is incomplete")
            latches = {row[1] for row in shard_rows}
            if len(latches) != 1:
                raise RuntimeError("replicated trust latch diverged")
            now = dt.datetime.now(dt.UTC)
            decision = compute_trust_tier(
                self._workspace_trust_events_tx(transaction, workspace_id),
                owner_identity_status=owner.identity_status if owner else "none",
                trust_latched_at=shard_rows[0][1],
                trust_override_tier=int(tier),
                qualifying_providers=self.trust_qualifying_providers,
                tier3_min_days=self.trust_tier3_min_days,
                tier3_min_paid_microdollars=self.trust_tier3_min_paid_microdollars,
                now=now,
                identity_bypass=bool(identity_bypass),
            )
            record = TrustOverride(
                workspace_id=workspace_id,
                tier=int(tier),
                identity_bypass=bool(identity_bypass),
                operator_identity=operator_identity.strip(),
                reason=reason.strip(),
                set_at=now,
            )
            transaction.insert_or_update(
                table="tr_trust_override",
                columns=(
                    "workspace_id",
                    "tier",
                    "identity_bypass",
                    "operator_identity",
                    "reason",
                    "set_at",
                ),
                values=[(
                    record.workspace_id,
                    record.tier,
                    record.identity_bypass,
                    record.operator_identity,
                    record.reason,
                    record.set_at,
                )],
            )
            transaction.insert_or_update(
                table=CREDIT_BALANCE_TABLE,
                columns=(
                    "workspace_id",
                    "shard",
                    "trust_tier",
                    "trust_computed_at",
                    "trust_override_tier",
                ),
                values=[
                    (
                        workspace_id,
                        int(shard),
                        decision.effective_tier,
                        now,
                        int(tier),
                    )
                    for shard, _latch in shard_rows
                ],
            )
            return record

        return self._run_in_transaction(txn)

    def _existing_operator_abuse(self, abuse_ref: str) -> tuple[str, str] | None:
        with self._database.snapshot() as snapshot:
            rows = list(
                snapshot.execute_sql(
                    "SELECT workspace_id, kind FROM tr_trust_event "
                    "WHERE provider=@provider AND adverse_ref=@adverse_ref",
                    params={"provider": "operator", "adverse_ref": abuse_ref},
                    param_types={
                        "provider": self._param_types.STRING,
                        "adverse_ref": self._param_types.STRING,
                    },
                )
            )
        if len(rows) > 1:
            raise RuntimeError("operator abuse reference dedup invariant violated")
        return None if not rows else (str(rows[0][0]), str(rows[0][1]))

    def record_workspace_abuse_and_demote(
        self,
        workspace_id: str,
        *,
        abuse_ref: str,
        operator_identity: str,
        reason: str,
    ) -> bool:
        abuse_ref = abuse_ref.strip()
        operator_identity = operator_identity.strip()
        reason = reason.strip()
        if not abuse_ref or not operator_identity or not reason:
            raise ValueError("abuse_ref, operator identity and reason are required")

        def txn(transaction: Any) -> bool:
            existing = list(
                transaction.execute_sql(
                    "SELECT workspace_id, kind FROM tr_trust_event "
                    "WHERE provider=@provider AND adverse_ref=@adverse_ref",
                    params={"provider": "operator", "adverse_ref": abuse_ref},
                    param_types={
                        "provider": self._param_types.STRING,
                        "adverse_ref": self._param_types.STRING,
                    },
                )
            )
            if existing:
                if str(existing[0][0]) != workspace_id or str(existing[0][1]) != "abuse":
                    raise ValueError("abuse_ref_conflict")
                return False
            workspace = self._read_entity_tx(
                transaction, "workspace", workspace_id, Workspace
            )
            account = self._read_entity_tx(
                transaction, "credit", workspace_id, CreditAccount
            )
            if workspace is None or workspace.deleted or account is None:
                raise ValueError("workspace_not_found")
            shard_count = credit_shard_count(account)
            shard_rows = list(
                transaction.execute_sql(
                    "SELECT shard, trust_latched_at, billing_pause_causes, pause_epoch "
                    "FROM tr_credit_balance WHERE workspace_id=@pk AND shard>=0 "
                    "AND shard<@shard_count ORDER BY shard",
                    params={"pk": workspace_id, "shard_count": shard_count},
                    param_types={
                        "pk": self._param_types.STRING,
                        "shard_count": self._param_types.INT64,
                    },
                )
            )
            if [int(row[0]) for row in shard_rows] != list(range(shard_count)):
                raise RuntimeError("configured tr_credit_balance shard set is incomplete")
            replicated = {
                (row[1], tuple(sorted(row[2] or ())), int(row[3] or 0))
                for row in shard_rows
            }
            if len(replicated) != 1:
                raise RuntimeError("replicated trust controls diverged")
            latched_at, old_causes, _pause_epoch = next(iter(replicated))
            now = dt.datetime.now(dt.UTC)
            event = TrustEvent(
                workspace_id=workspace_id,
                event_id=f"abuse:{abuse_ref}",
                kind="abuse",
                provider="operator",
                amount_micro=0,
                original_payment_ref=None,
                adverse_ref=abuse_ref,
                occurred_at=now,
                recorded_at=now,
                payment_amount_micro=None,
                currency=None,
                credited_micro=None,
                recovered_micro=None,
                provider_subtype="operator",
                lifecycle_status="succeeded",
                cumulative_refunded=None,
                recovery_target=0,
                debit_status="debited",
                unrecovered_micro=0,
                provider_ordering_watermark=None,
            )
            if not insert_credit_trust_event(
                transaction, self._param_types, event
            ):
                return False
            insert_entity_dml_at(
                transaction,
                self._param_types,
                "trust_abuse",
                f"{workspace_id}#{abuse_ref}",
                _json_body(
                    {
                        "workspace_id": workspace_id,
                        "abuse_ref": abuse_ref,
                        "operator_identity": operator_identity,
                        "reason": reason,
                        "recorded_at": now.isoformat(),
                    }
                ),
                now,
            )
            causes = shard_pause_causes({*old_causes, "abuse"})
            updated = transaction.execute_update(
                "UPDATE tr_credit_balance SET trust_tier=0, "
                "trust_latched_at=COALESCE(trust_latched_at,@now), "
                "billing_pause_causes=@causes, pause_epoch=COALESCE(pause_epoch,0)+1, "
                "updated_at=@now WHERE workspace_id=@pk AND shard>=0 "
                "AND shard<@shard_count",
                params={
                    "now": now,
                    "causes": causes,
                    "pk": workspace_id,
                    "shard_count": shard_count,
                },
                param_types={
                    "now": self._param_types.TIMESTAMP,
                    "causes": self._param_types.Array(self._param_types.STRING),
                    "pk": self._param_types.STRING,
                    "shard_count": self._param_types.INT64,
                },
            )
            if int(updated) != shard_count:
                raise RuntimeError("abuse latch did not cover every active shard")
            workspace.billing_pause_causes = document_pause_causes(
                causes, workspace.billing_pause_causes
            )
            workspace.billing_paused = True
            workspace.billing_pause_reason = reason
            if update_entity_body_dml(
                transaction,
                self._param_types,
                "workspace",
                workspace_id,
                _json_body(workspace),
                now,
            ) != 1:
                raise RuntimeError("workspace disappeared during abuse latch")
            return True

        try:
            return self._run_in_transaction(txn)
        except Exception as exc:
            if not is_duplicate_key_error(exc):
                raise
            existing = self._existing_operator_abuse(abuse_ref)
            if existing == (workspace_id, "abuse"):
                return False
            raise ValueError("abuse_ref_conflict") from exc

    def clear_workspace_abuse_pause(
        self,
        workspace_id: str,
        *,
        abuse_ref: str,
        operator_identity: str,
        reason: str,
    ) -> bool:
        abuse_ref = abuse_ref.strip()
        operator_identity = operator_identity.strip()
        reason = reason.strip()
        if not abuse_ref or not operator_identity or not reason:
            raise ValueError("abuse_ref, operator identity and reason are required")
        audit_id = f"{workspace_id}#{abuse_ref}"

        def txn(transaction: Any) -> bool:
            if self._read_entity_tx(
                transaction, "trust_abuse_clear", audit_id, dict
            ) is not None:
                return False
            workspace = self._read_entity_tx(
                transaction, "workspace", workspace_id, Workspace
            )
            account = self._read_entity_tx(
                transaction, "credit", workspace_id, CreditAccount
            )
            if workspace is None or workspace.deleted or account is None:
                raise ValueError("workspace_not_found")
            shard_count = credit_shard_count(account)
            shard_rows = list(
                transaction.execute_sql(
                    "SELECT shard, billing_pause_causes, pause_epoch "
                    "FROM tr_credit_balance WHERE workspace_id=@pk AND shard>=0 "
                    "AND shard<@shard_count ORDER BY shard",
                    params={"pk": workspace_id, "shard_count": shard_count},
                    param_types={
                        "pk": self._param_types.STRING,
                        "shard_count": self._param_types.INT64,
                    },
                )
            )
            if [int(row[0]) for row in shard_rows] != list(range(shard_count)):
                raise RuntimeError("configured tr_credit_balance shard set is incomplete")
            controls = {
                (tuple(sorted(row[1] or ())), int(row[2] or 0))
                for row in shard_rows
            }
            if len(controls) != 1:
                raise RuntimeError("replicated pause controls diverged")
            old_causes, _pause_epoch = next(iter(controls))
            causes = shard_pause_causes(set(old_causes) - {"abuse"})
            now = dt.datetime.now(dt.UTC)
            insert_entity_dml_at(
                transaction,
                self._param_types,
                "trust_abuse_clear",
                audit_id,
                _json_body(
                    {
                        "workspace_id": workspace_id,
                        "abuse_ref": abuse_ref,
                        "operator_identity": operator_identity,
                        "reason": reason,
                        "cleared_at": now.isoformat(),
                    }
                ),
                now,
            )
            updated = transaction.execute_update(
                "UPDATE tr_credit_balance SET billing_pause_causes=@causes, "
                "pause_epoch=COALESCE(pause_epoch,0)+1, updated_at=@now "
                "WHERE workspace_id=@pk AND shard>=0 AND shard<@shard_count",
                params={
                    "causes": causes,
                    "now": now,
                    "pk": workspace_id,
                    "shard_count": shard_count,
                },
                param_types={
                    "causes": self._param_types.Array(self._param_types.STRING),
                    "now": self._param_types.TIMESTAMP,
                    "pk": self._param_types.STRING,
                    "shard_count": self._param_types.INT64,
                },
            )
            if int(updated) != shard_count:
                raise RuntimeError("abuse clear did not cover every active shard")
            workspace.billing_pause_causes = document_pause_causes(
                causes, workspace.billing_pause_causes
            )
            workspace.billing_paused = bool(workspace.billing_pause_causes)
            workspace.billing_pause_reason = reason
            if update_entity_body_dml(
                transaction,
                self._param_types,
                "workspace",
                workspace_id,
                _json_body(workspace),
                now,
            ) != 1:
                raise RuntimeError("workspace disappeared during abuse clear")
            return True

        try:
            return self._run_in_transaction(txn)
        except Exception as exc:
            if is_duplicate_key_error(exc):
                return False
            raise

    def backfill_owner_inventory(self, *, source_version: str, environment: str) -> int:
        source_version = source_version.strip()
        environment = environment.strip()
        if not source_version or not environment:
            raise ValueError("source_version and environment are required")

        def txn(transaction: Any) -> int:
            workspace_rows = list(
                transaction.execute_sql(
                    "SELECT id, body FROM tr_entities WHERE kind='workspace' ORDER BY id"
                )
            )
            expected: set[tuple[str, str]] = set()
            for workspace_id, raw in workspace_rows:
                workspace = _auth_record(str(raw), Workspace)
                if not workspace.deleted and not workspace.federated_home:
                    expected.add((workspace.owner_user_id, str(workspace_id)))
            actual = {
                (str(owner), str(workspace_id))
                for owner, workspace_id in transaction.execute_sql(
                    "SELECT owner_user_id, workspace_id FROM tr_owner_workspace "
                    "ORDER BY owner_user_id, workspace_id"
                )
            }
            for owner_user_id, workspace_id in sorted(expected - actual):
                self._insert_owner_inventory_tx(
                    transaction, owner_user_id, workspace_id
                )
            extra = sorted(actual - expected)
            if extra:
                transaction.delete(
                    "tr_owner_workspace", self._spanner.KeySet(keys=extra)
                )
            owners = {owner for owner, _workspace_id in expected | actual}
            for owner_user_id in sorted(owners):
                user = self._read_entity_tx(
                    transaction, "user", owner_user_id, User
                )
                if user is not None:
                    user.owner_workspace_count = sum(
                        owner == owner_user_id for owner, _workspace_id in expected
                    )
                    self._write_entity_tx(transaction, "user", user.id, user)
            now = dt.datetime.now(dt.UTC)
            transaction.insert_or_update(
                table="tr_trust_backfill",
                columns=(
                    "provider",
                    "account_id",
                    "environment",
                    "source",
                    "source_version",
                    "history_start",
                    "closed_through",
                    "consistency_delay_seconds",
                    "unmatched_count",
                    "semantic_mismatch_count",
                    "completed_at",
                ),
                values=[(
                    OWNER_INVENTORY_PROVIDER,
                    OWNER_INVENTORY_ACCOUNT_ID,
                    environment,
                    OWNER_INVENTORY_SOURCE,
                    source_version,
                    now,
                    now,
                    0,
                    0,
                    0,
                    now,
                )],
            )
            return len(expected ^ actual)

        return self._run_in_transaction(txn)

    def process_trust_demotion_remainders(self, *, limit: int = 25) -> int:
        if limit <= 0:
            return 0
        with self._database.snapshot() as snapshot:
            rows = list(
                snapshot.execute_sql(
                    "SELECT owner_user_id, workspace_id, target_identity_ceiling "
                    "FROM tr_trust_demotion_remainder ORDER BY created_at LIMIT @limit",
                    params={"limit": int(limit)},
                    param_types={"limit": self._param_types.INT64},
                )
            )
        completed = 0
        for owner_user_id, workspace_id, ceiling in rows:
            owner_id = str(owner_user_id)
            remainder_workspace_id = str(workspace_id)
            target_ceiling = int(ceiling)

            def txn(
                transaction: Any,
                *,
                owner_id: str = owner_id,
                remainder_workspace_id: str = remainder_workspace_id,
                target_ceiling: int = target_ceiling,
            ) -> bool:
                current = list(
                    transaction.execute_sql(
                        "SELECT target_identity_ceiling FROM tr_trust_demotion_remainder "
                        "WHERE owner_user_id=@owner AND workspace_id=@workspace",
                        params={
                            "owner": owner_id,
                            "workspace": remainder_workspace_id,
                        },
                        param_types={
                            "owner": self._param_types.STRING,
                            "workspace": self._param_types.STRING,
                        },
                    )
                )
                if not current:
                    return False
                override_rows = list(
                    transaction.execute_sql(
                        "SELECT identity_bypass FROM tr_trust_override "
                        "WHERE workspace_id=@pk",
                        params={"pk": remainder_workspace_id},
                        param_types={"pk": self._param_types.STRING},
                    )
                )
                identity_bypass = bool(override_rows and override_rows[0][0])
                account = self._read_entity_tx(
                    transaction, "credit", remainder_workspace_id, CreditAccount
                )
                if account is None:
                    raise RuntimeError("demotion remainder references missing credit")
                shard_count = credit_shard_count(account)
                shard_rows = list(
                    transaction.execute_sql(
                        "SELECT shard, trust_tier FROM tr_credit_balance "
                        "WHERE workspace_id=@pk AND shard>=0 AND shard<@shard_count "
                        "ORDER BY shard",
                        params={
                            "pk": remainder_workspace_id,
                            "shard_count": shard_count,
                        },
                        param_types={
                            "pk": self._param_types.STRING,
                            "shard_count": self._param_types.INT64,
                        },
                    )
                )
                if [int(row[0]) for row in shard_rows] != list(range(shard_count)):
                    raise RuntimeError(
                        "configured tr_credit_balance shard set is incomplete"
                    )
                now = dt.datetime.now(dt.UTC)
                if not identity_bypass:
                    transaction.insert_or_update(
                        table=CREDIT_BALANCE_TABLE,
                        columns=(
                            "workspace_id",
                            "shard",
                            "trust_tier",
                            "trust_computed_at",
                        ),
                        values=[
                            (
                                remainder_workspace_id,
                                int(shard),
                                min(int(tier or 0), target_ceiling),
                                now,
                            )
                            for shard, tier in shard_rows
                        ],
                    )
                transaction.delete(
                    "tr_trust_demotion_remainder",
                    self._spanner.KeySet(
                        keys=[(owner_id, remainder_workspace_id)]
                    ),
                )
                return True

            completed += int(self._run_in_transaction(txn))
        return completed

    def get_credit_account(self, workspace_id: str) -> CreditAccount | None:
        return self._read_entity("credit", workspace_id, CreditAccount)

    def _credit_shard_count_loader(self, workspace_id: str) -> Callable[[], int]:
        def load() -> int:
            account = self.get_credit_account(workspace_id)
            if account is None:
                # The typed balance cannot be administered safely without its
                # control-plane account/config row. Treat this as drift, not as
                # an implicit one-shard account.
                raise CreditShardConfigurationMissingError(
                    "credit account not found while selecting shard"
                )
            return credit_shard_count(account)

        return load

    def _credit_shard_count(self, workspace_id: str) -> int:
        return self._credit_shard_counts.get(
            workspace_id,
            self._credit_shard_count_loader(workspace_id),
        )

    def _credit_shard_candidates(self, workspace_id: str) -> tuple[int, ...]:
        return randomized_credit_shards(self._credit_shard_count(workspace_id))

    def _refresh_credit_shard_candidates(self, workspace_id: str) -> tuple[int, ...]:
        count = self._credit_shard_counts.refresh(
            workspace_id,
            self._credit_shard_count_loader(workspace_id),
        )
        return randomized_credit_shards(count)

    def _credit_row_gate(
        self, workspace_id: str | None, kind: str, *, writes_credit_row: bool,
    ) -> contextlib.AbstractContextManager[GatePass]:
        """The workspace's process-local turn for one credit-row transaction.

        Applies only when all of these hold; otherwise the body runs at once:

        * the gate is on (``workspace_billing_gate_width``);
        * the transaction writes the workspace's credit row. A BYOK-only
          reserve holds no credit and neither does its settle, so two of
          them have no row to take turns on;
        * this process knows the workspace to have exactly one credit shard,
          so the row is the one every such transaction writes. The count is
          only peeked, never loaded. A sharded workspace spreads its
          transactions over rows by design, and a count this process has
          not loaded is not guessed: its settles would otherwise take turns
          across rows and spend each other's budget. The settle does not
          know its shard before it reads the reservation, so the count is
          what there is to go on; the workspace's next reserve loads it;
        * the caller has a Spanner deadline to wait inside (every request
          path; not the settle-outbox drain, whose applies already take
          turns).

        The caller's transaction is the body of the ``with`` and runs the
        same with or without a slot (workspace_billing_gate.py).
        """
        settings = self.trust_settings
        width = getattr(settings, "workspace_billing_gate_width", 0)
        wait_ms = getattr(settings, "workspace_billing_gate_wait_ms", 0)
        max_waiters = getattr(settings, "workspace_billing_gate_max_waiters", 0)
        if (
            not workspace_id
            or not writes_credit_row
            or type(width) is not int or width <= 0
            or type(wait_ms) is not int or wait_ms <= 0
            or type(max_waiters) is not int or max_waiters <= 0
        ):
            return ungated()
        if self._credit_shard_counts.peek(workspace_id) != 1:
            return ungated()
        from trusted_router.storage_gcp_io import shared_rpc_budget_remaining

        budget_seconds = shared_rpc_budget_remaining()
        if budget_seconds is None:
            return ungated()
        return workspace_billing_gate(
            workspace_id,
            width=width,
            max_waiters=max_waiters,
            wait_seconds=wait_ms / 1000,
            budget_seconds=budget_seconds,
            kind=kind,
            # A settle, refund or finalize completes a request that already
            # holds credit, and has the shorter budget: it goes before a
            # waiting reserve, which is new work.
            first=kind != "authorize",
        )

    @staticmethod
    def _holds_credit(authorization: Any) -> bool:
        """Whether this authorization's settle writes the credit row: its
        hold is on credit (any credit candidate), not BYOK-only."""
        usage_type = getattr(authorization, "usage_type", None)
        return usage_type is not None and UsageType.coerce(usage_type) == UsageType.CREDITS

    def _heal_stale_debt_mark(
        self,
        workspace_id: str,
        *,
        on_read: Callable[[list[int], int | None], None] | None = None,
    ) -> bool:
        """Clear a debt mark the workspace's balance no longer bears out.

        A mark is stale when code that does not know it credited the workspace
        without clearing it: older revisions during a rollout, or a rollback
        and roll forward. Section 4.7: once the signed sum is not negative,
        the negative rows are covered from the others and the mark is cleared
        on every row. A snapshot finds it first, so a refusal of an unmarked
        workspace pays one read and takes no lock. True if a mark was cleared.

        `on_read`, if given, is handed the snapshot's rows (each one's
        headroom) and its read timestamp, the read a one-row workspace's 402
        names (credit_refusal_read.py). It is only told: a callback that
        raises is logged and the heal goes on as if it had not been given.
        The snapshot is multi-use only so that the client keeps that
        timestamp; it makes one read.
        """
        from trusted_router.storage_gcp_authorize import snapshot_read_timestamp_ns

        pt = self._param_types
        with self._database.snapshot(multi_use=True) as snapshot:
            rows = list(
                snapshot.execute_sql(
                    "SELECT total_credits - total_usage - reserved, COALESCE(in_debt, FALSE) "
                    "FROM tr_credit_balance WHERE workspace_id=@pk",
                    params={"pk": workspace_id},
                    param_types={"pk": pt.STRING},
                )
            )
            read_timestamp_ns = snapshot_read_timestamp_ns(snapshot)
        if on_read is not None:
            try:
                on_read([int(row[0]) for row in rows], read_timestamp_ns)
            except Exception:
                log.warning(
                    "credit refusal read not noted; the heal goes on workspace=%s",
                    workspace_id,
                    exc_info=True,
                )
        if not any(bool(row[1]) for row in rows) or sum(int(row[0]) for row in rows) < 0:
            return False

        def txn(transaction: Any) -> bool:
            squared = cover_or_mark_credit(
                transaction, pt, workspace_id, now=dt.datetime.now(dt.UTC)
            )
            return not squared.marked

        healed = bool(self._run_in_transaction(txn))
        if healed:
            log.warning("credit.debt_mark_healed workspace=%s", workspace_id)
        return healed

    def _credit_rebalance_cooldown_allows(self, workspace_id: str) -> bool:
        from trusted_router import storage_gcp_credit_rebalance as rebalance_mod

        if not hasattr(self, "_rebalance_last_attempt"):
            self._rebalance_last_attempt = {}
        if not hasattr(self, "_rebalance_last_attempt_lock"):
            self._rebalance_last_attempt_lock = threading.Lock()
        attempts = self._rebalance_last_attempt
        now = time.monotonic()
        with self._rebalance_last_attempt_lock:
            last = attempts.get(workspace_id, float("-inf"))
            if now - last < rebalance_mod.REBALANCE_COOLDOWN_SECONDS:
                return False
            attempts[workspace_id] = now
            if len(attempts) > 10_000:
                cutoff = now - 60.0
                stale = [
                    stale_workspace
                    for stale_workspace, attempted_at in attempts.items()
                    if attempted_at < cutoff
                ]
                for stale_workspace in stale:
                    attempts.pop(stale_workspace, None)
            return True

    def add_members(
        self, workspace_id: str, emails: list[str], role: str = "member"
    ) -> list[Member]:
        users = [self.ensure_user(email) for email in emails]

        def txn(transaction: Any) -> list[Member]:
            # One read and at most one mutation per row: a mutation is not
            # visible to the transaction's later reads, so a repeated email
            # (or a case variant) must not read and write its row again.
            resolved: dict[str, Member] = {}
            for user_id in dict.fromkeys(user.id for user in users):
                member_key = _member_id(workspace_id, user_id)
                existing = self._read_entity_tx(transaction, "member", member_key, Member)
                if existing is not None and existing.role in MANAGER_ROLES:
                    resolved[user_id] = existing  # an add never rewrites a manager (MANAGER_ROLES)
                    continue
                member = Member(workspace_id=workspace_id, user_id=user_id, role=role)
                self._write_entity_tx(transaction, "member", member_key, member)
                resolved[user_id] = member
            return [resolved[user.id] for user in users]

        return self._run_in_transaction(txn)

    def remove_members(self, workspace_id: str, user_ids: list[str]) -> None:
        removed: list[str] = []
        for identifier in user_ids:
            user_id = self._resolve_user_identifier(identifier)
            if user_id is not None:
                removed.append(user_id)
        # Each user once: an id and an email naming one user would put one key
        # in the delete twice and freeze that user's keys twice.
        removed = list(dict.fromkeys(removed))
        if removed:
            self._delete_entities("member", [_member_id(workspace_id, user_id) for user_id in removed])
        for user_id in removed:
            freeze_chat_browser_keys(self, workspace_id, user_id)

    def list_members(self, workspace_id: str) -> list[Member]:
        return self._list_entities("member", prefix=f"{workspace_id}#", cls=Member)

    def _user_can_manage_tx(self, transaction: Any, user_id: str, workspace_id: str) -> bool:
        member = self._read_entity_tx(
            transaction, "member", _member_id(workspace_id, user_id), Member
        )
        return member is not None and member.role in MANAGER_ROLES

    def user_can_manage(self, user_id: str, workspace_id: str) -> bool:
        member = self._read_entity("member", _member_id(workspace_id, user_id), Member)
        return member is not None and member.role in {"owner", "admin"}

    def user_is_member(self, user_id: str, workspace_id: str) -> bool:
        return self._read_entity("member", _member_id(workspace_id, user_id), Member) is not None

    def get_user(self, user_id: str) -> User | None:
        return self._read_entity("user", user_id, User)

    def close_user_account(self, user_id: str) -> User | None:
        from trusted_router.storage_account_closure import close_spanner
        return close_spanner(self, user_id)

    def set_user_blocked(
        self, user_id: str, *, blocked: bool, operator_identity: str, reason: str
    ) -> bool:
        def txn(transaction: Any) -> bool:
            return apply_user_block(
                self._read_entity_tx(transaction, "user", user_id, User),
                blocked=blocked,
                operator_identity=operator_identity,
                reason=reason,
                write=lambda kind, key, value: self._write_entity_tx(
                    transaction, kind, key, value
                ),
            )

        return self._run_in_transaction(txn)

    def find_user_by_email(self, email: str) -> User | None:
        record = self._read_entity("email_user", _normalize_email(email), dict)
        if not record:
            return None
        return self.get_user(str(record["user_id"]))

    def find_user_by_wallet(self, address: str) -> User | None:
        record = self._read_entity("wallet_user", address.strip().lower(), dict)
        if not record:
            return None
        return self.get_user(str(record["user_id"]))

    def find_user_by_username(
        self, username: str, *, fallback_user_id: str = ""
    ) -> User | None:
        try:
            normalized = validate_creator_username(username)
        except ValueError:
            return None
        record = self._read_entity("username_user", normalized, dict)
        # Match the hit path, including user deserialization, on a miss.
        user = self.get_user(str(record["user_id"]) if record else fallback_user_id)
        return user if record else None

    def claim_user_username(self, user_id: str, username: str) -> User:
        normalized = validate_creator_username(username)

        def txn(transaction: Any) -> User:
            user = self._read_entity_tx(transaction, "user", user_id, User)
            if user is None:
                raise ValueError("user_not_found")
            if user.username:
                if user.username == normalized:
                    return user
                raise ValueError("creator_username_immutable")
            existing = self._read_entity_tx(
                transaction, "username_user", normalized, dict
            )
            if existing is not None and existing.get("user_id") != user_id:
                raise ValueError("creator_username_taken")
            user.username = normalized
            self._write_entity_tx(transaction, "user", user.id, user)
            self._write_entity_tx(
                transaction,
                "username_user",
                normalized,
                {"user_id": user.id},
            )
            return user

        return self._run_in_transaction(txn)

    def create_wallet_user(self, address: str) -> User:
        normalized = address.strip().lower()
        existing = self.find_user_by_wallet(normalized)
        if existing is not None:
            return existing

        def txn(transaction: Any) -> User:
            existing_record = self._read_entity_tx(transaction, "wallet_user", normalized, dict)
            if existing_record is not None:
                user = self._read_entity_tx(transaction, "user", existing_record["user_id"], User)
                if user is not None:
                    return user
            new_user = User(
                id=str(uuid.uuid4()),
                email=None,
                wallet_address=normalized,
                owner_workspace_count=1,
            )
            workspace = Workspace(
                id=str(uuid.uuid4()),
                name="Personal Workspace",
                owner_user_id=new_user.id,
            )
            member = Member(workspace_id=workspace.id, user_id=new_user.id, role="owner")
            credit = CreditAccount(
                workspace_id=workspace.id,
                shard_count=DEFAULT_NEW_BILLING_SHARDS,
            )
            self._write_entity_tx(transaction, "user", new_user.id, new_user)
            self._write_entity_tx(transaction, "wallet_user", normalized, {"user_id": new_user.id})
            self._write_entity_tx(transaction, "workspace", workspace.id, workspace)
            self._write_entity_tx(
                transaction, "member", _member_id(workspace.id, new_user.id), member
            )
            self._write_entity_tx(transaction, "credit", workspace.id, credit)
            self._seed_credit_balance_on_create(
                transaction,
                workspace.id,
                0,
                shard_count=credit.shard_count,
            )
            self._insert_owner_inventory_tx(transaction, new_user.id, workspace.id)
            return new_user

        return self._run_in_transaction(txn)

    def set_user_email(self, user_id: str, email: str) -> User | None:
        normalized_email = _normalize_email(email)

        def txn(transaction: Any) -> User | None:
            existing = self._read_entity_tx(transaction, "email_user", normalized_email, dict)
            if existing is not None and existing["user_id"] != user_id:
                return None
            user = self._read_entity_tx(transaction, "user", user_id, User)
            if user is None:
                return None
            previous_email = _normalize_email(user.email) if user.email else None
            if previous_email and previous_email != normalized_email:
                transaction.delete(
                    self.entity_table,
                    self._spanner.KeySet(keys=[("email_user", previous_email)]),
                )
            user.email = normalized_email
            if previous_email != normalized_email:
                user.email_verified = False
            self._write_entity_tx(transaction, "user", user.id, user)
            self._write_entity_tx(transaction, "email_user", normalized_email, {"user_id": user.id})
            return user

        return self._run_in_transaction(txn)

    def attach_verified_email(self, user_id: str, email: str) -> str:
        normalized_email = _normalize_email(email)

        def txn(transaction: Any) -> str:
            owner = self._read_entity_tx(transaction, "email_user", normalized_email, dict)
            if owner is not None and owner["user_id"] != user_id:
                return EMAIL_ATTACH_TAKEN
            user = self._read_entity_tx(transaction, "user", user_id, User)
            if user is None:
                return EMAIL_ATTACH_MISSING_USER
            previous_email = _normalize_email(user.email) if user.email else None
            if user.email_verified and previous_email:
                if previous_email != normalized_email:
                    return EMAIL_ATTACH_ALREADY_VERIFIED
                return EMAIL_ATTACH_ATTACHED
            if previous_email and previous_email != normalized_email:
                previous_owner = self._read_entity_tx(
                    transaction, "email_user", previous_email, dict
                )
                if previous_owner is not None and previous_owner["user_id"] == user_id:
                    transaction.delete(
                        self.entity_table,
                        self._spanner.KeySet(keys=[("email_user", previous_email)]),
                    )
            user.email = normalized_email
            user.email_verified = True
            self._write_entity_tx(transaction, "user", user.id, user)
            self._write_entity_tx(
                transaction, "email_user", normalized_email, {"user_id": user.id}
            )
            return EMAIL_ATTACH_ATTACHED

        return self._run_in_transaction(txn)

    def mark_user_email_verified(self, user_id: str) -> User | None:
        def txn(transaction: Any) -> User | None:
            user = self._read_entity_tx(transaction, "user", user_id, User)
            if user is None:
                return None
            user.email_verified = True
            self._write_entity_tx(transaction, "user", user.id, user)
            return user

        return self._run_in_transaction(txn)

    def _demote_owner_trust_tx(
        self, transaction: Any, owner_user_id: str, *, now: dt.datetime
    ) -> None:
        workspace_ids, shard_counts = self._owner_shard_counts_tx(
            transaction, owner_user_id
        )
        total_cost = sum(shard_counts) * TRUST_REPLICATED_COLUMN_COUNT
        remaining_budget = TRUST_OWNER_MUTATION_BUDGET
        for workspace_id, shard_count in zip(
            workspace_ids, shard_counts, strict=True
        ):
            cost = shard_count * TRUST_REPLICATED_COLUMN_COUNT
            if total_cost > TRUST_OWNER_MUTATION_BUDGET and cost > remaining_budget:
                transaction.insert_or_update(
                    table="tr_trust_demotion_remainder",
                    columns=(
                        "owner_user_id",
                        "workspace_id",
                        "target_identity_ceiling",
                        "created_at",
                        "attempts",
                        "last_error",
                    ),
                    values=[(owner_user_id, workspace_id, 1, now, 0, None)],
                )
                log.error(
                    "trust.identity_demotion_remainder owner=%s workspace=%s",
                    owner_user_id,
                    workspace_id,
                )
                continue
            remaining_budget -= cost
            bypass_rows = list(
                transaction.execute_sql(
                    "SELECT identity_bypass FROM tr_trust_override "
                    "WHERE workspace_id=@pk",
                    params={"pk": workspace_id},
                    param_types={"pk": self._param_types.STRING},
                )
            )
            identity_bypass = bool(bypass_rows and bypass_rows[0][0])
            rows = list(
                transaction.execute_sql(
                    "SELECT shard, trust_tier FROM tr_credit_balance "
                    "WHERE workspace_id=@pk AND shard>=0 AND shard<@shard_count "
                    "ORDER BY shard",
                    params={"pk": workspace_id, "shard_count": shard_count},
                    param_types={
                        "pk": self._param_types.STRING,
                        "shard_count": self._param_types.INT64,
                    },
                )
            )
            if [int(row[0]) for row in rows] != list(range(shard_count)):
                raise RuntimeError("configured tr_credit_balance shard set is incomplete")
            transaction.insert_or_update(
                table=CREDIT_BALANCE_TABLE,
                columns=(
                    "workspace_id",
                    "shard",
                    "trust_tier",
                    "trust_computed_at",
                ),
                values=[
                    (
                        workspace_id,
                        int(shard),
                        int(tier or 0) if identity_bypass else min(int(tier or 0), 1),
                        now,
                    )
                    for shard, tier in rows
                ],
            )

    def set_user_identity_status(
        self,
        user_id: str,
        *,
        status: str,
        session_id: str | None = None,
        session_url: str | None = None,
        decision_code: int | None = None,
        decision_reason: str | None = None,
        decision_reason_code: int | None = None,
        verified_name: str | None = None,
        increment_attempts: bool = False,
    ) -> User | None:
        def txn(transaction: Any) -> User | None:
            user = self._read_entity_tx(transaction, "user", user_id, User)
            if user is None:
                return None
            was_approved = user.identity_status == "approved"
            normalized = IdentityVerificationStatus.coerce(status)
            if normalized is IdentityVerificationStatus.APPROVED and not user.identity_verified_at:
                user.identity_verified_at = iso_now()
            if normalized is IdentityVerificationStatus.APPROVED:
                user.phone_last_refused = None
            user.identity_status = normalized.value
            if session_id is not None:
                if session_id != user.veriff_session_id or not user.veriff_session_created_at:
                    user.veriff_session_created_at = iso_now()
                user.veriff_session_id = session_id
            if session_url is not None:
                user.veriff_session_url = session_url
            if decision_code is not None:
                user.veriff_decision_code = decision_code
            if decision_reason is not None:
                user.veriff_decision_reason = decision_reason
            if decision_reason_code is not None:
                user.veriff_decision_reason_code = decision_reason_code
            if verified_name is not None:
                user.identity_verified_name = verified_name
            if increment_attempts:
                user.veriff_attempt_count += 1
            self._write_entity_tx(transaction, "user", user.id, user)
            if was_approved and normalized is not IdentityVerificationStatus.APPROVED:
                self._demote_owner_trust_tx(
                    transaction, user_id, now=dt.datetime.now(dt.UTC)
                )
            return user

        return self._run_in_transaction(txn)

    def apply_veriff_identity_decision(
        self,
        user_id: str,
        *,
        event_id: str,
        session_id: str,
        status: str,
        decision_code: int,
        decision_reason: str | None = None,
        decision_reason_code: int | None = None,
        verified_name: str | None = None,
    ) -> str:
        marker_id = f"veriff#{event_id}"

        def txn(transaction: Any) -> str:
            if self._read_entity_tx(transaction, "webhook_event", marker_id, dict):
                return "replayed"
            now = dt.datetime.now(dt.UTC)
            self._write_entity_tx(
                transaction, "webhook_event", marker_id, {"created_at": iso_now()}
            )
            user = self._read_entity_tx(transaction, "user", user_id, User)
            if user is None or user.veriff_session_id != session_id:
                return "ignored"
            was_approved = user.identity_status == "approved"
            normalized = IdentityVerificationStatus.coerce(status)
            if normalized is IdentityVerificationStatus.APPROVED and not user.identity_verified_at:
                user.identity_verified_at = iso_now()
            if normalized is IdentityVerificationStatus.APPROVED:
                user.phone_last_refused = None
            user.identity_status = normalized.value
            user.veriff_decision_code = decision_code
            if decision_reason is not None:
                user.veriff_decision_reason = decision_reason
            if decision_reason_code is not None:
                user.veriff_decision_reason_code = decision_reason_code
            if verified_name is not None:
                user.identity_verified_name = verified_name
            self._write_entity_tx(transaction, "user", user.id, user)
            if was_approved and normalized is not IdentityVerificationStatus.APPROVED:
                self._demote_owner_trust_tx(transaction, user_id, now=now)
            return "applied"

        return self._run_in_transaction(txn)

    def begin_phone_verification(
        self, user_id: str, phone: str, channel: str | None = None
    ) -> tuple[str, User] | None:
        # The code is generated inside the transaction and returned to the
        # caller to send; only its hash is persisted.
        holder: dict[str, str] = {}

        def txn(transaction: Any) -> User | None:
            user = self._read_entity_tx(transaction, "user", user_id, User)
            if user is None:
                return None
            holder["code"] = phone_verification.begin(user, phone, channel=channel)
            self._write_entity_tx(transaction, "user", user.id, user)
            return user

        user = self._run_in_transaction(txn)
        if user is None:
            return None
        return holder["code"], user

    def confirm_phone_verification(self, user_id: str, code: str) -> tuple[str, User | None]:
        holder: dict[str, str] = {}

        def txn(transaction: Any) -> User | None:
            user = self._read_entity_tx(transaction, "user", user_id, User)
            if user is None:
                return None
            # The attempt counter must be written whether or not the code
            # matched, or a failed guess would be free and the cap meaningless.
            holder["status"] = phone_verification.confirm(user, code).status
            self._write_entity_tx(transaction, "user", user.id, user)
            return user

        user = self._run_in_transaction(txn)
        return holder.get("status", "no_pending"), user

    def cancel_phone_verification(self, user_id: str) -> User | None:
        def txn(transaction: Any) -> User | None:
            user = self._read_entity_tx(transaction, "user", user_id, User)
            if user is None:
                return None
            phone_verification.cancel_pending(user)
            self._write_entity_tx(transaction, "user", user.id, user)
            return user

        return self._run_in_transaction(txn)

    def set_user_phone_last_refused(self, user_id: str, phone: str) -> User | None:
        def txn(transaction: Any) -> User | None:
            user = self._read_entity_tx(transaction, "user", user_id, User)
            if user is None:
                return None
            user.phone_last_refused = phone
            self._write_entity_tx(transaction, "user", user.id, user)
            return user

        return self._run_in_transaction(txn)

    def set_user_github_identity(
        self, user_id: str, login: str, account_created_at: str | None
    ) -> User | None:
        def txn(transaction: Any) -> User | None:
            user = self._read_entity_tx(transaction, "user", user_id, User)
            if user is None:
                return None
            user.github_login = login
            user.github_account_created_at = account_created_at
            self._write_entity_tx(transaction, "user", user.id, user)
            return user

        return self._run_in_transaction(txn)

    def set_user_paypal_payer_match(self, user_id: str, matches: bool) -> User | None:
        def txn(transaction: Any) -> User | None:
            user = self._read_entity_tx(transaction, "user", user_id, User)
            if user is None or user.paypal_payer_email_matches is matches:
                return user
            user.paypal_payer_email_matches = matches
            self._write_entity_tx(transaction, "user", user.id, user)
            return user

        return self._run_in_transaction(txn)

    def clear_user_phone(self, user_id: str) -> User | None:
        def txn(transaction: Any) -> User | None:
            user = self._read_entity_tx(transaction, "user", user_id, User)
            if user is None:
                return None
            phone_verification.clear(user)
            self._write_entity_tx(transaction, "user", user.id, user)
            return user

        return self._run_in_transaction(txn)

    # OAuth authorization codes delegate to storage_gcp_oauth_codes.
    def create_oauth_authorization_code(
        self,
        *,
        workspace_id: str,
        user_id: str | None,
        callback_url: str,
        key_label: str,
        ttl_seconds: int,
        app_id: int,
        limit_microdollars: int | None = None,
        limit_reset: str | None = None,
        expires_at: str | None = None,
        code_challenge: str | None = None,
        code_challenge_method: str | None = None,
        spawn_agent: str | None = None,
        spawn_cloud: str | None = None,
        client_app_id: str = "",
        scopes: list[str] | None = None,
        raw_code: str | None = None,
    ) -> tuple[str, OAuthAuthorizationCode]:
        return self.oauth_code_store.create(
            workspace_id=workspace_id,
            user_id=user_id,
            callback_url=callback_url,
            key_label=key_label,
            ttl_seconds=ttl_seconds,
            app_id=app_id,
            limit_microdollars=limit_microdollars,
            limit_reset=limit_reset,
            expires_at=expires_at,
            code_challenge=code_challenge,
            code_challenge_method=code_challenge_method,
            spawn_agent=spawn_agent,
            spawn_cloud=spawn_cloud,
            client_app_id=client_app_id,
            scopes=scopes,
            raw_code=raw_code,
        )

    def consume_oauth_authorization_code(self, raw_code: str) -> OAuthAuthorizationCode | None:
        return self.oauth_code_store.consume(raw_code)

    def create_consent_request(self, consent: ConsentRequest) -> ConsentRequest:
        self._write_entity("consent_request", consent.id, consent)
        return consent

    def get_consent_request(self, consent_id: str) -> ConsentRequest | None:
        return self._read_entity("consent_request", consent_id, ConsentRequest)

    def consume_consent_request(
        self, consent_id: str, *, user_id: str, workspace_id: str, csrf_token: str
    ) -> ConsentRequest | None:
        def txn(transaction: Any) -> ConsentRequest | None:
            consent = self._read_entity_tx(
                transaction, "consent_request", consent_id, ConsentRequest
            )
            if (
                consent is None
                or consent.consumed_at is not None
                or _is_expired(consent.consent_expires_at)
                or consent.user_id != user_id
                or consent.workspace_id != workspace_id
                or not hmac.compare_digest(consent.csrf_token, csrf_token)
            ):
                return None
            consent.consumed_at = iso_now()
            self._write_entity_tx(transaction, "consent_request", consent.id, consent)
            return consent

        return self._run_in_transaction(txn)

    def create_oauth_app(self, app: OAuthApp) -> OAuthApp:
        return self.oauth_app_store.create(app)

    def get_oauth_app(self, app_id: str) -> OAuthApp | None:
        return self.oauth_app_store.get(app_id)

    def list_oauth_apps_for_user(self, owner_user_id: str) -> list[OAuthApp]:
        return self.oauth_app_store.list_for_user(owner_user_id)

    def update_oauth_app(
        self,
        app_id: str,
        *,
        patch: dict[str, Any],
    ) -> OAuthApp | None:
        return self.oauth_app_store.update(app_id, patch=patch)

    # API key + per-key spend cap. The actual logic lives in
    # storage_gcp_keys.SpannerApiKeys; these methods are thin delegations.
    def create_api_key(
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
    ) -> tuple[str, ApiKey]:
        # Keep every new key at the workspace's established write scale.
        # Lifetime limits use escrowed per-shard sub-budgets, so retaining an
        # exact cap no longer requires recreating a single hot key-limit row.
        usage_shard_count = 1 if budget_strict else self._credit_shard_count(workspace_id)
        return self.api_keys.create(
            workspace_id=workspace_id,
            name=name,
            creator_user_id=creator_user_id,
            management=management,
            raw_key=raw_key,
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
            tags=tags,
            scopes=scopes,
            app_id=app_id,
            usage_shard_count=usage_shard_count,
        )

    def get_key_by_hash(self, key_hash: str) -> ApiKey | None:
        return self.api_keys.get_by_hash(key_hash)

    def upsert_federated_api_key(self, record: dict[str, Any]) -> ApiKey:
        """Persist a key record resolved from the home plane.

        Identity only: no salt/secret_hash (a peer never holds home-issued
        key material) and NO credits — a federated key seeds at ZERO local
        balance, because copying a balance mints money. Spending on this
        plane requires an explicit transfer.
        """
        # Spanner is the HOME plane in this topology: it ISSUES keys, it does
        # not learn them from a peer. Federation-in is gated by
        # federation_home_base_url, which is empty on GCP, so this is
        # unreachable there. Raising beats a plausible-looking write that
        # silently creates a key with no secret material in the directory
        # of record.
        _ = record
        raise NotImplementedError(
            "GCP is the federation home plane; it does not import federated keys"
        )

    # --- Cross-plane credit transfer ---------------------------------------
    #
    # See trusted_router.storage_gcp_credit_transfer for the implementation and
    # the two ways it necessarily differs from the Postgres one: the escrow
    # debit is a conditional PLAN over the sharded balance (Spanner has no
    # single authoritative row to decrement), and the refund's serialization is
    # re-derived from the insert-once row plus Spanner's read-set validation
    # rather than copied from `SELECT ... FOR UPDATE`, which Spanner does not
    # have. `tests/conformance/test_store_semantics.py` holds this store to the
    # SAME assertions as Postgres via the `spanner-fake` backend.

    def open_credit_transfer(
        self,
        *,
        transfer_id: str,
        workspace_id: str,
        amount_microdollars: int,
        destination: str,
    ) -> CreditTransfer:
        return spanner_credit_transfer.open_credit_transfer(
            database=self._database,
            param_types=self._param_types,
            read_entity_tx=self._read_entity_tx,
            transfer_id=transfer_id,
            workspace_id=workspace_id,
            amount_microdollars=amount_microdollars,
            destination=destination,
        )

    def get_credit_transfer(self, transfer_id: str) -> CreditTransfer | None:
        return spanner_credit_transfer.get_credit_transfer(
            read_entity=self._read_entity, transfer_id=transfer_id
        )

    def list_open_credit_transfers(
        self, limit: int = 100, *, after_id: str = ""
    ) -> list[CreditTransfer]:
        return spanner_credit_transfer.list_open_credit_transfers(
            database=self._database,
            param_types=self._param_types,
            read_entity_tx=self._read_entity_tx,
            limit=limit,
            after_id=after_id,
        )

    def resolve_credit_transfer(self, *, transfer_id: str, outcome: str) -> CreditTransfer:
        return spanner_credit_transfer.resolve_credit_transfer(
            database=self._database,
            param_types=self._param_types,
            read_entity_tx=self._read_entity_tx,
            transfer_id=transfer_id,
            outcome=outcome,
        )

    def claim_credit_transfer(
        self,
        *,
        transfer_id: str,
        workspace_id: str,
        amount_microdollars: int,
        source: str,
        accept: bool,
    ) -> str:
        return spanner_credit_transfer.claim_credit_transfer(
            database=self._database,
            param_types=self._param_types,
            read_entity_tx=self._read_entity_tx,
            transfer_id=transfer_id,
            workspace_id=workspace_id,
            amount_microdollars=amount_microdollars,
            source=source,
            accept=accept,
        )

    def apply_federated_usage(
        self,
        *,
        source_plane: str,
        authorization_id: str,
        workspace_id: str,
        cost_microdollars: int,
        daily_cap_microdollars: int,
    ) -> str:
        from trusted_router import storage_gcp_federated_settlement

        return storage_gcp_federated_settlement.apply_federated_usage(
            self._database,
            self._param_types,
            source_plane=source_plane,
            authorization_id=authorization_id,
            workspace_id=workspace_id,
            cost_microdollars=cost_microdollars,
            daily_cap_microdollars=daily_cap_microdollars,
        )

    def get_key_by_lookup_hash(self, lookup_hash: str) -> ApiKey | None:
        return self.api_keys.get_by_lookup_hash(lookup_hash)

    def get_key_by_raw(self, raw_key: str) -> ApiKey | None:
        return self.api_keys.get_by_raw(raw_key)

    def gateway_api_key_auth_context(
        self, lookup_hash: str,
        boot_kid: str | None = None,
    ) -> ApiKeyAuthContext | None:
        """Resolve enclave metadata in one strong, primary-key-bounded query.

        Point joins and the BYOK prefix range use the tr_entities primary key.
        The workspace belongs to the canonical key, never to the lookup
        pointer's optional metadata. LEFT JOIN preserves unavailable-workspace
        errors independently of invalid-key errors. No positive state is cached.
        """
        with self._database.snapshot() as snapshot:
            rows = list(snapshot.execute_sql(
                _GATEWAY_API_KEY_AUTH_CONTEXT_SQL,
                params={"lookup_hash": lookup_hash, "boot_kid": boot_kid},
                param_types={"lookup_hash": self._param_types.STRING,
                             "boot_kid": self._param_types.STRING},
            ))
        if not rows:
            return None
        api_key = _auth_record(str(rows[0][0]), ApiKey)
        workspace = _auth_record(str(rows[0][1]), Workspace) if rows[0][1] is not None else None
        if workspace is not None and workspace.deleted:
            workspace = None
        return ApiKeyAuthContext(
            api_key=api_key, workspace=workspace,
            byok_rows={str(entity_id): str(body) for entity_id, body in rows[0][2]},
            boot_record_body=str(rows[0][3]) if rows[0][3] is not None else None,
            boot_record_loaded=boot_kid is not None,
        )

    def api_key_auth_context(self, raw_key: str) -> ApiKeyAuthContext | None:
        """Resolve and verify an API key with its workspace and creator in one strong RPC."""
        lookup_hash = lookup_hash_api_key(raw_key)
        with self._database.snapshot() as snapshot:
            rows = list(
                snapshot.execute_sql(
                    _API_KEY_AUTH_CONTEXT_SQL,
                    params={"lookup_hash": lookup_hash},
                    param_types={"lookup_hash": self._param_types.STRING},
                )
            )
        if not rows:
            return None
        api_key = _auth_record(str(rows[0][0]), ApiKey)
        if not verify_api_key(raw_key, api_key.salt, api_key.secret_hash):
            return None
        workspace = _auth_record(str(rows[0][1]), Workspace) if rows[0][1] is not None else None
        if workspace is not None and workspace.deleted:
            workspace = None
        creator = _auth_record(str(rows[0][2]), User) if rows[0][2] is not None else None
        return ApiKeyAuthContext(
            api_key=api_key,
            workspace=workspace,
            creator_disabled=creator is not None and creator.disabled,
        )

    def list_keys(self, workspace_id: str) -> list[ApiKey]:
        return self.api_keys.list_for_workspace(workspace_id)

    def list_api_keys_with_usage(
        self,
        workspace_id: str,
        *,
        limit: int | None = None,
        offset: int = 0,
        include_disabled: bool = True,
    ) -> list[ApiKeyUsageSnapshot]:
        return self.api_keys.list_with_usage_for_workspace(
            workspace_id, limit=limit, offset=offset, include_disabled=include_disabled,
        )

    def delete_keys(self, workspace_id: str, key_hashes: list[str]) -> dict[str, bool]:
        return self.api_keys.delete_many(workspace_id, key_hashes)

    def record_chat_browser_key(
        self, workspace_id: str, user_id: str, key_hash: str, *, expires_at: str | None = None,
    ) -> None:
        self._write_entity(
            CHAT_BROWSER_KEY_INDEX_KIND,
            chat_browser_key_index_id(workspace_id, user_id, key_hash),
            chat_browser_key_index_body(workspace_id, user_id, key_hash, expires_at),
        )

    def chat_browser_key_hashes(self, workspace_id: str, user_id: str) -> list[str]:
        """One key-range read of this user's index rows (primary key prefix)."""
        refs = self._list_entities(
            CHAT_BROWSER_KEY_INDEX_KIND,
            prefix=chat_browser_key_index_prefix(workspace_id, user_id),
            cls=dict,
        )
        return [str(ref["key_id"]) for ref in refs]

    def list_chat_browser_keys(
        self, workspace_id: str, user_id: str, *, key_hashes: list[str] | None = None,
    ) -> list[ApiKeyUsageSnapshot]:
        """The index read (unless ``key_hashes`` is given), then per key one
        point read of the record and one strong typed point-read of its
        usage."""
        wanted = (
            self.chat_browser_key_hashes(workspace_id, user_id)
            if key_hashes is None else sorted(set(key_hashes))
        )
        snapshots: list[ApiKeyUsageSnapshot] = []
        for key_hash in wanted:
            key = self.get_key_by_hash(key_hash)
            if key is None or not is_users_chat_browser_key(key, workspace_id, user_id):
                continue
            snapshots.append(api_key_usage_from_typed(key, self.typed_key_usage(key.hash)))
        return snapshots

    def forget_chat_browser_keys(
        self, workspace_id: str, user_id: str, key_hashes: list[str],
    ) -> None:
        if key_hashes:
            self._delete_entities(
                CHAT_BROWSER_KEY_INDEX_KIND,
                [chat_browser_key_index_id(workspace_id, user_id, h) for h in key_hashes],
            )

    def forget_expired_chat_browser_keys(
        self, workspace_id: str, user_id: str, *, expired_before: str,
    ) -> None:
        """The index key-range read, then one delete if anything expired."""
        refs = self._list_entities(
            CHAT_BROWSER_KEY_INDEX_KIND,
            prefix=chat_browser_key_index_prefix(workspace_id, user_id),
            cls=dict,
        )
        self.forget_chat_browser_keys(
            workspace_id,
            user_id,
            [str(ref["key_id"]) for ref in refs if chat_browser_key_index_expired(ref, expired_before)],
        )

    def delete_key(self, key_hash: str) -> bool:
        return self.api_keys.delete(key_hash)

    def supports_key_writes(self) -> bool:
        return True

    def workspace_owner_usernames(self, workspace_ids: list[str]) -> dict[str, str | None]:
        def batch(kind: str, ids: list[str]) -> dict[str, Any]:
            if not ids:
                return {}
            with self._database.snapshot() as snapshot:
                rows = snapshot.execute_sql(
                    "SELECT id, body FROM tr_entities WHERE kind=@kind AND id IN UNNEST(@ids)",
                    params={"kind": kind, "ids": ids},
                    param_types={"kind": self._param_types.STRING,
                                 "ids": self._param_types.Array(self._param_types.STRING)},
                )
                return {str(row[0]): json.loads(row[1]) for row in rows}
        workspaces = batch("workspace", list(set(workspace_ids)))
        users = batch("user", list({w["owner_user_id"] for w in workspaces.values()}))
        return {wid: users.get(workspaces.get(wid, {}).get("owner_user_id"), {}).get("username")
                for wid in workspace_ids}

    def supports_user_credit_transfers(self) -> bool:
        return True

    def update_key(self, key_hash: str, patch: dict[str, Any]) -> ApiKey | None:
        return self.api_keys.update(key_hash, patch)

    # BYOK delegates to storage_gcp_byok.SpannerByok.
    def upsert_byok_provider(
        self,
        *,
        workspace_id: str,
        provider: str,
        secret_ref: str,
        key_hint: str | None,
        encrypted_secret: EncryptedSecretEnvelope | None = None,
    ) -> ByokProviderConfig:
        return self.byok_store.upsert(
            workspace_id=workspace_id,
            provider=provider,
            secret_ref=secret_ref,
            key_hint=key_hint,
            encrypted_secret=encrypted_secret,
        )

    def list_byok_providers(self, workspace_id: str) -> list[ByokProviderConfig]:
        return self.byok_store.list_for_workspace(workspace_id)

    def get_byok_provider(self, workspace_id: str, provider: str) -> ByokProviderConfig | None:
        return self.byok_store.get(workspace_id, provider)

    def get_byok_providers(
        self, workspace_id: str, providers: list[str],
    ) -> dict[str, ByokProviderConfig | None]:
        """Read all candidate credentials once, strongly, including missing keys."""
        ids = {f"{workspace_id}#{provider}": provider for provider in providers}
        configs: dict[str, ByokProviderConfig | None] = dict.fromkeys(providers)
        if not ids:
            return configs
        with self._database.snapshot() as snapshot:
            rows = snapshot.execute_sql(
                "SELECT id, body FROM tr_entities WHERE kind=@kind AND id IN UNNEST(@ids)",
                params={"kind": "byok", "ids": list(ids)},
                param_types={"kind": self._param_types.STRING,
                             "ids": self._param_types.Array(self._param_types.STRING)},
            )
            for entity_id, body in rows:
                configs[ids[str(entity_id)]] = _auth_record(str(body), ByokProviderConfig)
        return configs

    def delete_byok_provider(self, workspace_id: str, provider: str) -> bool:
        return self.byok_store.delete(workspace_id, provider)

    def create_custom_model(
        self,
        *,
        owner_user_id: str,
        owner_workspace_id: str,
        name: str,
        base_model_id: str,
        hidden_prompt: str,
        owner_username: str | None = None,
        markup_basis_points: int = 0,
        enabled: bool = True,
        slug: str | None = None,
    ) -> CustomModel:
        user = self.get_user(owner_user_id)
        resolved_username = owner_username or (
            local_creator_username(user) if user is not None else "dev-creator"
        )
        return self.custom_model_store.create(
            owner_user_id=owner_user_id,
            owner_workspace_id=owner_workspace_id,
            owner_username=resolved_username,
            name=name,
            base_model_id=base_model_id,
            hidden_prompt=hidden_prompt,
            markup_basis_points=markup_basis_points,
            enabled=enabled,
            slug=slug,
        )

    def list_custom_models_for_user(self, owner_user_id: str) -> list[CustomModel]:
        return self.custom_model_store.list_for_user(owner_user_id)

    def get_custom_model(self, model_id: str) -> CustomModel | None:
        return self.custom_model_store.get(model_id)

    def update_custom_model(
        self,
        model_id: str,
        *,
        owner_user_id: str,
        patch: dict[str, Any],
    ) -> CustomModel | None:
        return self.custom_model_store.update(
            model_id,
            owner_user_id=owner_user_id,
            patch=patch,
        )

    def delete_custom_model(self, model_id: str, *, owner_user_id: str) -> bool:
        return self.custom_model_store.delete(model_id, owner_user_id=owner_user_id)

    def create_user_model(
        self,
        *,
        owner_user_id: str,
        owner_workspace_id: str,
        name: str,
        kind: str,
        owner_username: str | None = None,
        description: str = "",
        display_identity: str = "handle",
        display_name: str = "",
        endpoint_url: str,
        upstream_model_id: str | None = None,
        encrypted_endpoint_api_key: EncryptedSecretEnvelope | None = None,
        endpoint_key_hint: str | None = None,
        encrypted_signing_secret: EncryptedSecretEnvelope | None = None,
        supports_streaming: bool = True,
        heartbeat_interval_seconds: int | None = None,
        max_concurrency: int = 4,
        prompt_price_microdollars_per_million_tokens: int = 0,
        completion_price_microdollars_per_million_tokens: int = 0,
        human_verified: bool = False,
        enabled: bool = True,
        status: str = "active",
        slug: str | None = None,
    ) -> UserProvidedModel:
        user = self.get_user(owner_user_id)
        resolved_username = owner_username or (
            local_creator_username(user) if user is not None else "dev-creator"
        )
        return self.user_model_store.create(
            owner_user_id=owner_user_id,
            owner_workspace_id=owner_workspace_id,
            owner_username=resolved_username,
            name=name,
            kind=kind,
            description=description,
            display_identity=display_identity,
            display_name=display_name,
            endpoint_url=endpoint_url,
            upstream_model_id=upstream_model_id,
            encrypted_endpoint_api_key=encrypted_endpoint_api_key,
            endpoint_key_hint=endpoint_key_hint,
            encrypted_signing_secret=encrypted_signing_secret,
            supports_streaming=supports_streaming,
            heartbeat_interval_seconds=heartbeat_interval_seconds,
            max_concurrency=max_concurrency,
            prompt_price_microdollars_per_million_tokens=(
                prompt_price_microdollars_per_million_tokens
            ),
            completion_price_microdollars_per_million_tokens=(
                completion_price_microdollars_per_million_tokens
            ),
            human_verified=human_verified,
            enabled=enabled,
            status=status,
            slug=slug,
        )

    def list_user_models_for_user(self, owner_user_id: str) -> list[UserProvidedModel]:
        return self.user_model_store.list_for_user(owner_user_id)

    def get_user_model(self, model_id: str) -> UserProvidedModel | None:
        return self.user_model_store.get(model_id)

    def get_user_models_by_ids(
        self,
        model_ids: list[str],
    ) -> dict[str, UserProvidedModel]:
        return self.user_model_store.get_many(model_ids)

    def update_user_model(
        self,
        model_id: str,
        *,
        owner_user_id: str,
        patch: dict[str, Any],
    ) -> UserProvidedModel:
        return self.user_model_store.update(
            model_id,
            owner_user_id=owner_user_id,
            patch=patch,
        )

    def delete_user_model(self, model_id: str, *, owner_user_id: str) -> bool:
        return self.user_model_store.delete(model_id, owner_user_id=owner_user_id)

    def set_user_model_online(
        self,
        model_id: str,
        *,
        owner_user_id: str,
        online: bool,
    ) -> UserProvidedModel:
        return self.user_model_store.set_online(
            model_id,
            owner_user_id=owner_user_id,
            online=online,
        )

    def record_user_model_heartbeat(
        self,
        model_id: str,
        *,
        expires_at: str,
    ) -> UserProvidedModel:
        return self.user_model_store.record_heartbeat(model_id, expires_at=expires_at)

    def record_user_model_probe(
        self,
        model_id: str,
        *,
        status: str,
        checked_at: str,
    ) -> UserProvidedModel:
        return self.user_model_store.record_probe(
            model_id,
            status=status,
            checked_at=checked_at,
        )

    def record_user_model_dispatch_result(
        self,
        model_id: str,
        *,
        success: bool,
    ) -> UserProvidedModel:
        return self.user_model_store.record_dispatch_result(model_id, success=success)

    def acquire_user_model_slot(
        self,
        model_id: str,
        authorization_id: str,
        *,
        limit: int,
        ttl_seconds: int,
    ) -> bool:
        return self.user_model_store.acquire_slot(
            model_id,
            authorization_id,
            limit=limit,
            ttl_seconds=ttl_seconds,
        )

    def release_user_model_slot(self, model_id: str, authorization_id: str) -> None:
        self.user_model_store.release_slot(model_id, authorization_id)

    def list_public_user_models(
        self,
        *,
        kind: str | None = None,
    ) -> list[UserProvidedModel]:
        return self.user_model_store.list_public(kind=kind)

    def create_broadcast_destination(
        self,
        *,
        workspace_id: str,
        type: str,
        name: str,
        endpoint: str,
        enabled: bool = True,
        include_content: bool = False,
        method: str = "POST",
        encrypted_api_key: EncryptedSecretEnvelope | None = None,
        encrypted_headers: EncryptedSecretEnvelope | None = None,
        header_names: list[str] | None = None,
    ) -> BroadcastDestination:
        return self.broadcast_store.create(
            workspace_id=workspace_id,
            type=type,
            name=name,
            endpoint=endpoint,
            enabled=enabled,
            include_content=include_content,
            method=method,
            encrypted_api_key=encrypted_api_key,
            encrypted_headers=encrypted_headers,
            header_names=header_names,
        )

    def list_broadcast_destinations(self, workspace_id: str) -> list[BroadcastDestination]:
        return self.broadcast_store.list_for_workspace(workspace_id)

    def get_broadcast_destination(
        self, workspace_id: str, destination_id: str
    ) -> BroadcastDestination | None:
        return self.broadcast_store.get(workspace_id, destination_id)

    def update_broadcast_destination(
        self,
        workspace_id: str,
        destination_id: str,
        **patch: Any,
    ) -> BroadcastDestination | None:
        return self.broadcast_store.update(workspace_id, destination_id, **patch)

    def delete_broadcast_destination(self, workspace_id: str, destination_id: str) -> bool:
        return self.broadcast_store.delete(workspace_id, destination_id)

    def enqueue_broadcast_delivery(
        self,
        *,
        workspace_id: str,
        destination_id: str,
        generation_id: str,
        settle_body: dict[str, Any],
    ) -> BroadcastDeliveryJob:
        return self.broadcast_store.enqueue_delivery(
            workspace_id=workspace_id,
            destination_id=destination_id,
            generation_id=generation_id,
            settle_body=settle_body,
        )

    def due_broadcast_deliveries(self, *, limit: int = 100) -> list[BroadcastDeliveryJob]:
        return self.broadcast_store.due_deliveries(limit=limit)

    def claim_broadcast_deliveries(
        self,
        *,
        limit: int = 100,
        lease_seconds: int = 60,
    ) -> list[BroadcastDeliveryJob]:
        return self.broadcast_store.claim_deliveries(limit=limit, lease_seconds=lease_seconds)

    def mark_broadcast_delivery(
        self,
        job_id: str,
        *,
        success: bool,
        error: str | None = None,
        lease_owner: str | None = None,
    ) -> BroadcastDeliveryJob | None:
        return self.broadcast_store.mark_delivery(
            job_id,
            success=success,
            error=error,
            lease_owner=lease_owner,
        )

    def design_purchases(self) -> DesignJobs:
        return self.design_jobs

    def prepare_video_job(self, job: VideoJob) -> tuple[VideoJob, bool]:
        return self.video_job_store.prepare(job)

    def get_video_job(self, job_id: str) -> VideoJob | None:
        return self.video_job_store.get(job_id)

    def get_video_job_for_key(self, job_id: str, key_hash: str) -> VideoJob | None:
        return self.video_job_store.get_for_key(job_id, key_hash)

    def mark_video_job_queued(
        self,
        job_id: str,
        *,
        provider_job_id: str,
        provider: str,
        endpoint_id: str,
        provider_model: str,
        quoted_microdollars: int,
        poll_after_seconds: int,
    ) -> VideoJob | None:
        return self.video_job_store.mark_queued(
            job_id,
            provider_job_id=provider_job_id,
            provider=provider,
            endpoint_id=endpoint_id,
            provider_model=provider_model,
            quoted_microdollars=quoted_microdollars,
            poll_after_seconds=poll_after_seconds,
        )

    def claim_video_jobs(
        self,
        *,
        lease_owner: str,
        limit: int,
        lease_seconds: int,
        excluded_models: frozenset[str] = frozenset(),
    ) -> list[VideoJob]:
        return self.video_job_store.claim_due(
            lease_owner=lease_owner,
            limit=limit,
            lease_seconds=lease_seconds,
            excluded_models=excluded_models,
        )

    def update_video_job(
        self,
        job_id: str,
        *,
        status: str,
        lease_owner: str | None = None,
        provider_status: str | None = None,
        generation_id: str | None = None,
        error: str | None = None,
        poll_after_seconds: int = 5,
    ) -> VideoJob | None:
        return self.video_job_store.update(
            job_id,
            status=status,
            lease_owner=lease_owner,
            provider_status=provider_status,
            generation_id=generation_id,
            error=error,
            poll_after_seconds=poll_after_seconds,
        )

    def mark_video_job_cleaned(self, job_id: str) -> VideoJob | None:
        return self.video_job_store.mark_cleaned(job_id)

    def credit_workspace_typed_direct(
        self,
        workspace_id: str,
        amount_microdollars: int,
        event_id: str,
        *,
        provenance: CreditProvenance,
        payment_amount_microdollars: int | None = None,
        currency: str | None = None,
        lifetime_topup_user_id: str | None = None,
        required_owner_user_id: str | None = None,
    ) -> bool:
        def txn(transaction: Any) -> tuple[bool, tuple[AdverseTrustResult, ...]]:
            # Serialize eligibility with the grant and ownership/deletion updates.
            # Omitted by existing payment callers to preserve their semantics.
            if required_owner_user_id is not None:
                workspace = self._read_entity_tx(transaction, "workspace", workspace_id, Workspace)
                if (workspace is None or workspace.deleted
                        or workspace.owner_user_id != required_owner_user_id):
                    raise ValueError("credit_workspace_owner_mismatch")
            if self._read_entity_tx(transaction, "stripe_event", event_id, dict) is not None:
                return False, ()
            amount = int(amount_microdollars)
            account = self._read_entity_tx(transaction, "credit", workspace_id, CreditAccount)
            if account is None:
                raise ValueError("credit account not found")
            now = dt.datetime.now(dt.UTC).replace(microsecond=0)
            created_at = now.isoformat().replace("+00:00", "Z")
            trust_event = payment_or_grant_event(
                workspace_id,
                event_id,
                amount,
                provenance,
                recorded_at=now,
                payment_amount_microdollars=payment_amount_microdollars,
                currency=currency,
            )
            trust_event_inserted = insert_credit_trust_event(
                transaction, self._param_types, trust_event
            )
            credited_fact_event_ids: tuple[str, ...] = ()
            if not trust_event_inserted:
                if provenance.source == "gift_card":
                    # No backfill can know the intended recipient of a bearer
                    # gift. Never adopt an unrelated workspace's payment fact.
                    return False, ()
                # The guarded insert found a fact for this provider and
                # PaymentIntent under another event id. Two cases, and only the
                # stripe_event marker tells them apart:
                #   * the fact's own event id has a marker: a live credit already
                #     happened (a second Stripe event for the same payment), so
                #     this is a replay and nothing is credited;
                #   * no marker: the fact was written by a scan before this
                #     webhook was processed. Answering credited:false here made
                #     Stripe stop retrying and would have zeroed the payment
                #     forever (2026-09-04). Credit exactly once and mark both ids.
                existing = (
                    _read_payment_tx(
                        transaction,
                        self._param_types,
                        provider=trust_event.provider,
                        original_payment_ref=str(trust_event.original_payment_ref),
                    )
                    if trust_event.kind == "payment" and trust_event.original_payment_ref
                    else None
                )
                if existing is None or (
                    self._read_entity_tx(transaction, "stripe_event", existing.event_id, dict)
                    is not None
                ):
                    return False, ()
                safe_log(
                    log,
                    logging.WARNING,
                    "credit.uncredited_trust_fact_credited provider=%s payment_ref=%s "
                    "fact_event_id=%s event_id=%s",
                    trust_event.provider,
                    trust_event.original_payment_ref,
                    existing.event_id,
                    event_id,
                )
                credited_fact_event_ids = (existing.event_id,)
            self._credit_workspace_balance_tx(
                transaction,
                workspace_id,
                amount,
                now=now,
                account=account,
            )
            if lifetime_topup_user_id is not None:
                self._increment_lifetime_topup_tx(
                    transaction,
                    lifetime_topup_user_id,
                    amount,
                    now=now,
                )

            # The marker names the PaymentIntent it credited so a later
            # historical backfill can derive credit evidence locally instead
            # of through Stripe's 30-day Events API (P1 review, finding 6).
            marker_body: dict[str, Any] = {"created_at": created_at}
            if provenance.external_ref:
                marker_body["provider"] = provenance.provider
                marker_body["payment_intent"] = provenance.external_ref
            insert_entity_dml_at(
                transaction,
                self._param_types,
                "stripe_event",
                event_id,
                _json_body(marker_body),
                now,
            )
            for fact_event_id in credited_fact_event_ids:
                # Mark the scan-written fact as credited so a later Stripe event
                # for the same PaymentIntent is a replay, not a second credit.
                insert_entity_dml_at(
                    transaction,
                    self._param_types,
                    "stripe_event",
                    fact_event_id,
                    _json_body({"created_at": created_at, "credited_by_event_id": event_id}),
                    now,
                )
            drained: tuple[AdverseTrustResult, ...] = ()
            if provenance.external_ref is not None:
                drained = drain_matching_trust_inbox_tx(
                    transaction,
                    self._param_types,
                    provider=provenance.provider,
                    original_payment_ref=provenance.external_ref,
                    now=now,
                    read_entity_tx=self._read_entity_tx,
                    write_entity_tx=self._write_entity_trust_dml_tx,
                )
            return True, drained

        credited, drained = self._run_in_transaction(txn)
        for result in drained:
            self._alert_unrecovered_principal(result)
        return credited

    def _alert_unrecovered_principal(self, result: AdverseTrustResult) -> None:
        from trusted_router.services.trust_recovery import alert_unrecovered_principal

        alert_unrecovered_principal(result, self)

    def record_adverse_trust_event(self, event: AdverseTrustEvent) -> AdverseTrustResult:
        now = dt.datetime.now(dt.UTC).replace(microsecond=0)

        def txn(transaction: Any) -> AdverseTrustResult:
            resolved_event = event
            result = apply_adverse_trust_event_tx(
                transaction,
                self._param_types,
                event,
                now=now,
                read_entity_tx=self._read_entity_tx,
                write_entity_tx=self._write_entity_trust_dml_tx,
            )
            if result is None and event.provider == "stripe":
                x402_event = dataclasses.replace(event, provider="x402")
                x402_result = apply_adverse_trust_event_tx(
                    transaction,
                    self._param_types,
                    x402_event,
                    now=now,
                    read_entity_tx=self._read_entity_tx,
                    write_entity_tx=self._write_entity_trust_dml_tx,
                )
                if x402_result is not None:
                    resolved_event = x402_event
                    result = x402_result
            if result is not None:
                return result
            insert_trust_inbox_tx(
                transaction,
                self._param_types,
                resolved_event,
                received_at=now,
            )
            return AdverseTrustResult("inbox", provider=resolved_event.provider)

        result = self._run_in_transaction(txn)
        if result.outcome in {"stale", "illegal"}:
            safe_log(
                log,
                logging.WARNING,
                "trust.adverse_transition_%s provider=%s adverse_ref=%s status=%s",
                result.outcome,
                event.provider,
                event.adverse_ref,
                event.lifecycle_status,
            )
        self._alert_unrecovered_principal(result)
        return result

    def list_stale_trust_inbox(
        self, *, older_than: dt.datetime
    ) -> tuple[Any, ...]:
        from trusted_router.storage_models import TrustInboxRow

        with self._database.snapshot() as snapshot:
            rows = snapshot.execute_sql(
                "SELECT provider, adverse_ref, payload, received_at "
                "FROM tr_trust_inbox WHERE received_at<@older_than "
                "AND NOT EXISTS (SELECT 1 FROM tr_entities WHERE kind='trust_inbox_resolution' "
                "AND id=CONCAT(tr_trust_inbox.provider, ':', tr_trust_inbox.adverse_ref)) "
                "ORDER BY received_at, provider, adverse_ref",
                params={"older_than": older_than},
                param_types={"older_than": self._param_types.TIMESTAMP},
            )
            return tuple(TrustInboxRow(*row) for row in rows)

    def credit_event_recorded(self, event_id: str) -> bool:
        return self._read_entity("stripe_event", event_id, dict) is not None

    def credit_workspace_once(
        self, workspace_id: str, amount_microdollars: int, event_id: str,
        *, required_owner_user_id: str | None = None,
    ) -> bool:
        return self.credit_workspace_typed_direct(
            workspace_id,
            amount_microdollars,
            event_id,
            required_owner_user_id=required_owner_user_id,
            provenance=CreditProvenance(
                source="grant",
                provider="system",
                external_ref=None,
                occurred_at=dt.datetime.now(dt.UTC),
            ),
        )

    # Earnings & movement primitives -----------------------------------------

    @staticmethod
    def _positive_money_amount(amount_microdollars: int) -> int:
        amount = int(amount_microdollars)
        if amount <= 0:
            raise ValueError("amount_must_be_positive")
        return amount

    def _credit_workspace_balance_tx(
        self,
        transaction: Any,
        workspace_id: str,
        amount_microdollars: int,
        *,
        now: dt.datetime,
        account: CreditAccount | None = None,
    ) -> None:
        if account is None:
            account = self._read_entity_tx(transaction, "credit", workspace_id, CreditAccount)
        if account is None:
            raise ValueError("credit_account_not_found")
        amount = int(amount_microdollars)
        shard_count = credit_shard_count(account)
        if amount >= 0:
            # Money coming in repays the workspace's negative rows first, then
            # unrecovered payment claims, and only then is spread (fast-admission
            # design section 4.7, `credit_debt`).
            try:
                take_credit_inflow(
                    transaction,
                    self._param_types,
                    workspace_id,
                    amount,
                    landing_shard=None,
                    absorb=lambda offered: absorb_unrecovered_recovery_tx(
                        transaction,
                        self._param_types,
                        workspace_id=workspace_id,
                        amount_micro=offered,
                        shard_count=shard_count,
                        now=now,
                        read_entity_tx=self._read_entity_tx,
                        write_entity_tx=self._write_entity_trust_dml_tx,
                    ),
                    now=now,
                    shard_count=shard_count,
                )
            except CreditRowsIncomplete as incomplete:
                # A credit that cannot reach every configured shard would land
                # somewhere it should not, or nowhere: roll the whole grant back.
                raise RuntimeError(
                    "missing authoritative tr_credit_balance shard "
                    f"{incomplete.missing_shard} for workspace {workspace_id}"
                ) from None
            return
        # A negative grant takes money out: spread it as before, then cover a
        # row it left negative, or mark the rows.
        for shard, delta in enumerate(distribute_credit_amount(amount, shard_count)):
            updated = credit_credit_shard(
                transaction,
                self._param_types,
                workspace_id,
                delta,
                shard=shard,
                now=now,
            )
            if updated != 1:
                raise RuntimeError(
                    "missing authoritative tr_credit_balance shard "
                    f"{shard} for workspace {workspace_id}"
                )
        cover_or_mark_credit(transaction, self._param_types, workspace_id, now=now)

    def _write_entity_trust_dml_tx(
        self,
        transaction: Any,
        kind: str,
        entity_id: str,
        value: Any,
    ) -> None:
        updated = update_entity_body_dml(
            transaction,
            self._param_types,
            kind,
            entity_id,
            _json_body(value),
            dt.datetime.now(dt.UTC),
        )
        if int(updated) != 1:
            raise RuntimeError("trust transaction lost its workspace compatibility row")

    def _increment_lifetime_topup_tx(
        self,
        transaction: Any,
        user_id: str,
        amount_microdollars: int,
        *,
        now: dt.datetime,
    ) -> None:
        pt = self._param_types
        updated = transaction.execute_update(
            "UPDATE tr_user_lifetime_topup "
            "SET total_microdollars = total_microdollars + @amount, updated_at=@now "
            "WHERE user_id=@user_id",
            params={"amount": int(amount_microdollars), "now": now, "user_id": user_id},
            param_types={
                "amount": pt.INT64,
                "now": pt.TIMESTAMP,
                "user_id": pt.STRING,
            },
        )
        if updated == 0:
            transaction.execute_update(
                "INSERT INTO tr_user_lifetime_topup "
                "(user_id, total_microdollars, updated_at) "
                "VALUES (@user_id, @amount, @now)",
                params={"user_id": user_id, "amount": int(amount_microdollars), "now": now},
                param_types={
                    "user_id": pt.STRING,
                    "amount": pt.INT64,
                    "now": pt.TIMESTAMP,
                },
            )

    def _insert_credit_movement_tx(
        self,
        transaction: Any,
        *,
        account_id: str,
        movement_id: str,
        kind: str,
        amount_microdollars: int,
        counterparty_account_id: str | None = None,
        custom_model_id: str | None = None,
        authorization_id: str | None = None,
        created_at: dt.datetime,
    ) -> None:
        pt = self._param_types
        transaction.execute_update(
            "INSERT INTO tr_credit_movement "
            "(account_id, movement_id, kind, amount_microdollars, "
            "counterparty_account_id, custom_model_id, authorization_id, created_at) "
            "VALUES (@account_id, @movement_id, @kind, @amount, @counterparty, "
            "@custom_model_id, @authorization_id, @created_at)",
            params={
                "account_id": account_id,
                "movement_id": movement_id,
                "kind": kind,
                "amount": int(amount_microdollars),
                "counterparty": counterparty_account_id,
                "custom_model_id": custom_model_id,
                "authorization_id": authorization_id,
                "created_at": created_at,
            },
            param_types={
                "account_id": pt.STRING,
                "movement_id": pt.STRING,
                "kind": pt.STRING,
                "amount": pt.INT64,
                "counterparty": pt.STRING,
                "custom_model_id": pt.STRING,
                "authorization_id": pt.STRING,
                "created_at": pt.TIMESTAMP,
            },
        )

    def _hold_pool_key_tx(
        self, tx: Any, workspace_id: str, key_hash: str, amount: int,
    ) -> dict[str, Any]:
        """Book a Pool order to its key in the debit's transaction.

        Returns the budget the hold marker remembers, or raises KeyRefused to
        roll the debit back. Every shard is read (the lifetime limit is
        checked for the whole key), so every shard is locked first.
        """
        key = self._read_entity_tx(tx, "api_key", key_hash, ApiKey)
        needed = pool_budget.counters_needed(key, workspace_id, key_hash)
        rows = self._pool_counters_tx(tx, key_hash, list(range(needed))) if needed else []
        budget = pool_budget.reserve(key, rows, workspace_id, key_hash, amount, pool_budget.clock())
        if budget is None:
            raise pool_budget.KeyRefused
        self._write_pool_counters_tx(tx, key_hash, rows, set(pool_budget.part_shards(budget)))
        if budget["booked"]:
            self._note_pool_open_tx(tx, key_hash, 1)
        return budget

    def _note_pool_open_tx(self, tx: Any, key_hash: str, change: int) -> None:
        """Count a Pool order booked to the key (+1) or closed (-1), in that
        hold's or close's transaction (``pool_budget.POOL_OPEN_KIND``)."""
        kind = pool_budget.POOL_OPEN_KIND
        record = self._read_entity_tx(tx, kind, key_hash, dict)
        count = (0 if record is None else int(record.get("open") or 0)) + change
        if count < 0:
            log.error("pool_budget.open_count_negative key_hash=%s", key_hash)
            count = 0
        now = dt.datetime.now(dt.UTC)
        if record is None:
            if count:
                insert_entity_dml_at(tx, self._param_types, kind, key_hash, _json_body({"open": count}), now)
        elif count == 0:
            delete_entity_dml(tx, self._param_types, kind, key_hash)
        elif update_entity_body_dml(
            tx, self._param_types, kind, key_hash, _json_body({"open": count}), now,
        ) != 1:
            raise RuntimeError("Pool open count disappeared")

    def _remember_refusal_tx(self, tx: Any, workspace_id: str, event_id: str) -> str:
        """Record a refused guarded debit unless the id already has an answer."""
        marker = self._read_entity_tx(tx, "stripe_event", event_id, dict)
        if marker is not None:
            return "refused" if marker.get("outcome") == "refused" else "duplicate"
        now = dt.datetime.now(dt.UTC).replace(microsecond=0)
        insert_entity_dml_at(
            tx,
            self._param_types,
            "stripe_event",
            event_id,
            _json_body(
                {"created_at": _iso_timestamp(now), "workspace_id": workspace_id, "outcome": "refused"}
            ),
            now,
        )
        return "refused"

    def _pool_counters_tx(
        self, tx: Any, key_hash: str, shards: list[int],
    ) -> list[pool_budget.Counter]:
        """Lock, in shard order, then read the key's counter rows ``shards``.

        One hinted single-row lock each (lock_key_row_statement), in one batch
        RPC, so the writes that follow never upgrade a shared lock. A missing
        row matches nothing; the caller decides what that means.
        """
        from trusted_router.storage_gcp_batch_dml import execute_batch_dml

        pt = self._param_types
        execute_batch_dml(
            tx,
            [lock_key_row_statement(pt, key_hash, shard) for shard in shards],
            [(0, 1)] * len(shards),
        )
        counters = []
        for shard in shards:
            for row in tx.execute_sql(
                "SELECT shard, limit_micro, usage, byok_usage, reserved, include_byok, "
                "day_start, day_usage, week_start, week_usage, month_start, month_usage "
                "FROM tr_key_limit WHERE key_hash=@kh AND shard=@shard",
                params={"kh": key_hash, "shard": shard},
                param_types={"kh": pt.STRING, "shard": pt.INT64},
            ):
                counters.append(pool_budget.Counter.from_row(row))
        return counters

    def _write_pool_counters_tx(
        self, tx: Any, key_hash: str, rows: list[pool_budget.Counter], shards: set[int],
    ) -> None:
        """Write back usage and window usage of the rows locked and read in
        this transaction: a Pool order is booked as usage, never as
        ``reserved`` (pool_budget)."""
        pt = self._param_types
        for row in rows:
            if row.shard not in shards:
                continue
            params: dict[str, Any] = {"kh": key_hash, "shard": row.shard, "usage": row.usage}
            types = {"kh": pt.STRING, "shard": pt.INT64, "usage": pt.INT64}
            for name in pool_budget.WINDOWS:
                params[name], params[name + "_usage"] = row.windows[name]
                types[name], types[name + "_usage"] = pt.TIMESTAMP, pt.INT64
            if tx.execute_update(
                "UPDATE tr_key_limit SET usage=@usage, "
                "day_start=@daily, day_usage=@daily_usage, week_start=@weekly, week_usage=@weekly_usage, "
                "month_start=@monthly, month_usage=@monthly_usage, updated_at=CURRENT_TIMESTAMP() "
                "WHERE key_hash=@kh AND shard=@shard", params=params, param_types=types,
            ) != 1:
                raise RuntimeError("lost Pool key counter")

    def settle_pool_key(
        self, workspace_id: str, key_hash: str, event_id: str, held: int, actual: int,
    ) -> None:
        def finish(tx: Any) -> None:
            marker = self._read_entity_tx(tx, "stripe_event", event_id, dict)
            budget = pool_budget.pending(marker, workspace_id, key_hash, held, actual)
            if budget is None:
                return
            key = self._read_entity_tx(tx, "api_key", key_hash, ApiKey)
            # Spanner keeps a deleted key's rows for settlements in flight.
            shards = pool_budget.settle_shards(key, budget, held, actual, rows_outlive_key=True)
            if shards:
                rows = self._pool_counters_tx(tx, key_hash, shards)
                changed = pool_budget.settle(rows, budget, held, actual)
                self._write_pool_counters_tx(tx, key_hash, rows, changed)
            if budget["booked"]:
                self._note_pool_open_tx(tx, key_hash, -1)
            budget["actual"] = actual
            # DML, like every other write here: these transactions never mix
            # in mutations (storage_gcp_counter_dml).
            if update_entity_body_dml(
                tx, self._param_types, "stripe_event", event_id, _json_body(marker),
                dt.datetime.now(dt.UTC),
            ) != 1:
                raise RuntimeError("Pool hold marker disappeared")

        self._run_in_transaction(finish)

    def debit_workspace_guarded(
        self,
        workspace_id: str,
        amount_microdollars: int,
        event_id: str,
        *,
        kind: str,
        custom_model_id: str | None = None,
        authorization_id: str | None = None,
        remember_refusal: bool = False,
        pool_key_hash: str | None = None,
    ) -> str:
        amount = self._positive_money_amount(amount_microdollars)
        if pool_key_hash is not None:
            pool_budget.require_pool_hold(kind, remember_refusal, pool_key_hash)
        if remember_refusal:
            require_remembered_refusal_id(event_id, kind)

        class _GuardedDebitInvariantError(RuntimeError):
            """Rollback if shard zero still rejects after an in-transaction rebalance."""

        def attempt(transaction: Any, *, final: bool) -> tuple[str, int]:
            marker = self._read_entity_tx(transaction, "stripe_event", event_id, dict)
            if marker is not None:
                # A remembered refusal answers "refused" for ever; any other
                # marker means the id was already used by a completed operation.
                refused = marker.get("outcome") == "refused"
                return ("refused" if refused else "duplicate"), 1
            account = self._read_entity_tx(transaction, "credit", workspace_id, CreditAccount)
            shard_count = 1 if account is None else credit_shard_count(account)
            now = dt.datetime.now(dt.UTC).replace(microsecond=0)

            def record_refusal() -> tuple[str, int]:
                insert_entity_dml_at(
                    transaction,
                    self._param_types,
                    "stripe_event",
                    event_id,
                    _json_body(
                        {
                            "created_at": _iso_timestamp(now),
                            "workspace_id": workspace_id,
                            "outcome": "refused",
                        }
                    ),
                    now,
                )
                return "refused", shard_count

            if not debit_workspace_credit(
                transaction,
                self._param_types,
                workspace_id,
                amount,
                now=now,
            ):
                # The conditional debit of shard zero changed no row (short or
                # absent). Without remember_refusal, keep the old behaviour
                # (never record anything). With remember_refusal and no credit
                # account entity, record the refusal at once. On a multi-shard
                # account, the first attempt returns "insufficient" so the outer
                # code can rebalance in a separate transaction and retry. When a
                # credit account exists and either it has one shard or this is
                # the final attempt, read every configured shard row via
                # rebalance_credit_tx in this same transaction before deciding:
                # INSUFFICIENT records the refusal, INCOMPLETE returns
                # "insufficient" without recording, and MOVED/NOT_NEEDED retries
                # the shard-zero debit in this transaction.
                if not remember_refusal:
                    return "insufficient", shard_count
                if account is None:
                    return record_refusal()
                if not final and shard_count > 1:
                    return "insufficient", shard_count

                from trusted_router import (
                    storage_gcp_credit_rebalance as rebalance_mod,
                )

                rebalance = rebalance_mod.rebalance_credit_tx(
                    transaction,
                    self._param_types,
                    workspace_id=workspace_id,
                    shard_count=shard_count,
                    target_shard=0,
                    estimate=amount,
                )
                outcome = rebalance["outcome"]
                if outcome == rebalance_mod.RebalanceOutcome.INSUFFICIENT:
                    return record_refusal()
                if outcome == rebalance_mod.RebalanceOutcome.INCOMPLETE:
                    return "insufficient", shard_count
                if outcome in (
                    rebalance_mod.RebalanceOutcome.MOVED,
                    rebalance_mod.RebalanceOutcome.NOT_NEEDED,
                ):
                    if not debit_workspace_credit(
                        transaction,
                        self._param_types,
                        workspace_id,
                        amount,
                        now=now,
                    ):
                        raise _GuardedDebitInvariantError(
                            "shard zero rejected debit after in-transaction rebalance"
                        )
                else:  # pragma: no cover - closed outcome set
                    raise _GuardedDebitInvariantError(
                        f"unexpected rebalance outcome: {outcome!r}"
                    )
            accepted: dict[str, Any] = {"created_at": _iso_timestamp(now), "workspace_id": workspace_id}
            if pool_key_hash is not None:
                # After the credit row, as every transaction that takes both.
                accepted["pool_budget"] = self._hold_pool_key_tx(
                    transaction, workspace_id, pool_key_hash, amount,
                )
            self._insert_credit_movement_tx(
                transaction,
                account_id=workspace_id,
                movement_id=event_id,
                kind=kind,
                amount_microdollars=-amount,
                custom_model_id=custom_model_id,
                authorization_id=authorization_id,
                created_at=now,
            )
            insert_entity_dml_at(
                transaction,
                self._param_types,
                "stripe_event",
                event_id,
                _json_body(accepted),
                now,
            )
            return "accepted", shard_count

        def txn(transaction: Any) -> tuple[str, int]:
            return attempt(transaction, final=False)

        def txn_last(transaction: Any) -> tuple[str, int]:
            return attempt(transaction, final=True)

        try:
            status, shard_count = self._run_in_transaction(txn)
            if status == "insufficient" and shard_count > 1:
                from trusted_router import storage_gcp_credit_rebalance as rebalance_mod

                rebalance_mod.rebalance_credit_for_estimate(
                    self._database,
                    self._param_types,
                    workspace_id=workspace_id,
                    shard_count=shard_count,
                    target_shard=0,
                    estimate=amount,
                )
                status, _ = self._run_in_transaction(txn_last)
        except pool_budget.KeyRefused:
            # The debit rolled back with the key hold; remember the refusal.
            return str(self._run_in_transaction(
                lambda transaction: self._remember_refusal_tx(transaction, workspace_id, event_id)
            ))
        return status

    def credit_user_earnings(
        self,
        user_id: str,
        amount_microdollars: int,
        event_id: str,
        *,
        custom_model_id: str | None = None,
        payer_workspace_id: str | None = None,
    ) -> bool:
        amount = self._positive_money_amount(amount_microdollars)
        is_app_markup = event_id.startswith("app_markup_payout:")
        is_custom_markup = event_id.startswith("custom_model_markup_payout:")

        def txn(transaction: Any) -> bool:
            if self._read_entity_tx(transaction, "stripe_event", event_id, dict) is not None:
                return False
            now = dt.datetime.now(dt.UTC).replace(microsecond=0)
            pt = self._param_types
            updated = transaction.execute_update(
                "UPDATE tr_earnings_balance "
                "SET total_earned = total_earned + @amount, updated_at=@now "
                "WHERE user_id=@user_id AND shard=0",
                params={"amount": amount, "now": now, "user_id": user_id},
                param_types={
                    "amount": pt.INT64,
                    "now": pt.TIMESTAMP,
                    "user_id": pt.STRING,
                },
            )
            if updated == 0:
                transaction.execute_update(
                    "INSERT INTO tr_earnings_balance "
                    "(user_id, shard, total_earned, total_transferred, updated_at) "
                    "VALUES (@user_id, 0, @amount, 0, @now)",
                    params={"user_id": user_id, "amount": amount, "now": now},
                    param_types={
                        "user_id": pt.STRING,
                        "amount": pt.INT64,
                        "now": pt.TIMESTAMP,
                    },
                )
            self._insert_credit_movement_tx(
                transaction,
                account_id=f"user:{user_id}",
                movement_id=event_id,
                kind=(
                    "app_markup_payout"
                    if is_app_markup
                    else "custom_model_markup_payout"
                    if is_custom_markup
                    else "custom_model_payout"
                ),
                amount_microdollars=amount,
                counterparty_account_id=payer_workspace_id,
                custom_model_id=custom_model_id,
                authorization_id=(
                    event_id.split(":", 1)[1]
                    if is_app_markup
                    else custom_model_markup_authorization_id_from_payout_event_id(
                        event_id
                    )
                    if is_custom_markup
                    else user_model_authorization_id_from_payout_event_id(event_id)
                ),
                created_at=now,
            )
            insert_entity_dml_at(
                transaction,
                pt,
                "stripe_event",
                event_id,
                _json_body({"created_at": _iso_timestamp(now), "user_id": user_id}),
                now,
            )
            return True

        return self._run_in_transaction(txn)

    def transfer_earnings_to_workspace(
        self,
        user_id: str,
        workspace_id: str,
        amount_microdollars: int,
        event_id: str,
    ) -> str:
        amount = self._positive_money_amount(amount_microdollars)
        user_account_id = f"user:{user_id}"

        def txn(transaction: Any) -> str:
            if self._read_entity_tx(transaction, "stripe_event", event_id, dict) is not None:
                return "duplicate"
            now = dt.datetime.now(dt.UTC).replace(microsecond=0)
            pt = self._param_types
            updated = transaction.execute_update(
                "UPDATE tr_earnings_balance "
                "SET total_transferred = total_transferred + @amount, updated_at=@now "
                "WHERE user_id=@user_id AND shard=0 "
                "AND (total_earned - total_transferred) >= @amount",
                params={"amount": amount, "now": now, "user_id": user_id},
                param_types={
                    "amount": pt.INT64,
                    "now": pt.TIMESTAMP,
                    "user_id": pt.STRING,
                },
            )
            if updated == 0:
                return "insufficient"
            self._credit_workspace_balance_tx(
                transaction,
                workspace_id,
                amount,
                now=now,
            )
            insert_credit_trust_event(
                transaction,
                pt,
                payment_or_grant_event(
                    workspace_id,
                    event_id,
                    amount,
                    CreditProvenance(
                        source="grant",
                        provider="system",
                        external_ref=None,
                        occurred_at=now,
                    ),
                    recorded_at=now,
                ),
            )
            self._insert_credit_movement_tx(
                transaction,
                account_id=user_account_id,
                movement_id=event_id,
                kind="earnings_transfer_out",
                amount_microdollars=-amount,
                counterparty_account_id=workspace_id,
                created_at=now,
            )
            self._insert_credit_movement_tx(
                transaction,
                account_id=workspace_id,
                movement_id=event_id,
                kind="earnings_transfer_in",
                amount_microdollars=amount,
                counterparty_account_id=user_account_id,
                created_at=now,
            )
            insert_entity_dml_at(
                transaction,
                pt,
                "stripe_event",
                event_id,
                _json_body({"created_at": _iso_timestamp(now), "user_id": user_id}),
                now,
            )
            return "accepted"

        return self._run_in_transaction(txn)

    def transfer_workspace_credits(
        self,
        sender_workspace_id: str,
        recipient_workspace_id: str,
        amount_microdollars: int,
        transfer_id: str,
        *,
        daily_cap_microdollars: int,
        now: dt.datetime | None = None,
    ) -> tuple[str, CreditMovement | None]:
        """Move available credit and write both ledger sides atomically."""
        amount = self._positive_money_amount(amount_microdollars)
        cap = self._positive_money_amount(daily_cap_microdollars)
        occurred_at = (now or dt.datetime.now(dt.UTC)).astimezone(dt.UTC).replace(microsecond=0)
        day_start = occurred_at.replace(hour=0, minute=0, second=0, microsecond=0)
        pt = self._param_types

        def txn(transaction: Any) -> tuple[str, CreditMovement | None]:
            workspace = self._read_entity_tx(transaction, "workspace", sender_workspace_id, Workspace)
            if workspace is None:
                raise ValueError("sender_workspace_not_found")
            recipient_workspace = self._read_entity_tx(
                transaction, "workspace", recipient_workspace_id, Workspace
            )
            if recipient_workspace is None:
                raise ValueError("recipient_workspace_not_found")
            if workspace.billing_pause_causes or recipient_workspace.billing_pause_causes:
                return "paused", None
            # Read and write the same per-user counter inside this transaction.
            # Spanner also validates the missing-row read on the first send.
            owner = self._read_entity_tx(
                transaction, "user", workspace.owner_user_id, User
            )
            if owner is None:
                raise ValueError("sender_owner_not_found")
            counter_id = f"{owner.id}:{day_start.date().isoformat()}"
            counter = self._read_entity_tx(transaction, "user_transfer_daily", counter_id, dict)
            sent_today = int(counter["amount"]) if counter else 0
            outgoing = CreditMovement(
                account_id=sender_workspace_id,
                movement_id=transfer_id,
                kind="user_transfer_out",
                amount_microdollars=-amount,
                counterparty_account_id=recipient_workspace_id,
                created_at=_iso_timestamp(occurred_at),
            )
            won = transaction.execute_update(
                "INSERT OR IGNORE INTO tr_credit_movement "
                "(account_id, movement_id, kind, amount_microdollars, "
                "counterparty_account_id, custom_model_id, authorization_id, created_at) "
                "VALUES (@account_id, @movement_id, @kind, @amount, @counterparty, "
                "@custom_model_id, @authorization_id, @created_at)",
                params={
                    "account_id": sender_workspace_id,
                    "movement_id": transfer_id,
                    "kind": outgoing.kind,
                    "amount": -amount,
                    "counterparty": recipient_workspace_id,
                    "custom_model_id": None,
                    "authorization_id": None,
                    "created_at": occurred_at,
                },
                param_types={
                    "account_id": pt.STRING,
                    "movement_id": pt.STRING,
                    "kind": pt.STRING,
                    "amount": pt.INT64,
                    "counterparty": pt.STRING,
                    "custom_model_id": pt.STRING,
                    "authorization_id": pt.STRING,
                    "created_at": pt.TIMESTAMP,
                },
            )
            if won == 0:
                existing_rows = list(
                transaction.execute_sql(
                    "SELECT account_id, movement_id, kind, amount_microdollars, "
                    "counterparty_account_id, custom_model_id, authorization_id, created_at "
                    "FROM tr_credit_movement WHERE account_id=@account_id "
                    "AND movement_id=@movement_id",
                    params={"account_id": sender_workspace_id, "movement_id": transfer_id},
                    param_types={"account_id": pt.STRING, "movement_id": pt.STRING},
                    )
                )
                if not existing_rows:
                    raise RuntimeError("credit transfer claim disappeared")
                row = existing_rows[0]
                if str(row[2]) != "user_transfer_out":
                    raise RuntimeError("credit transfer id collides with another movement")
                return (
                    "duplicate",
                    CreditMovement(
                        account_id=str(row[0]),
                        movement_id=str(row[1]),
                        kind=str(row[2]),
                        amount_microdollars=int(row[3]),
                        counterparty_account_id=None if row[4] is None else str(row[4]),
                        custom_model_id=None if row[5] is None else str(row[5]),
                        authorization_id=None if row[6] is None else str(row[6]),
                        created_at=_iso_timestamp(row[7]),
                    ),
                )
            account = self._read_entity_tx(
                transaction, "credit", sender_workspace_id, CreditAccount
            )
            if account is None:
                self._delete_credit_transfer_claim_tx(
                    transaction, sender_workspace_id, transfer_id
                )
                return "insufficient", None
            shard_count = credit_shard_count(account)
            balance_rows = list(
                transaction.execute_sql(
                    "SELECT shard, total_credits, total_usage, reserved "
                    "FROM tr_credit_balance WHERE workspace_id=@workspace_id "
                    "AND shard>=0 AND shard<@shard_count ORDER BY shard",
                    params={
                        "workspace_id": sender_workspace_id,
                        "shard_count": shard_count,
                    },
                    param_types={"workspace_id": pt.STRING, "shard_count": pt.INT64},
                )
            )
            if [int(row[0]) for row in balance_rows] != list(range(shard_count)):
                raise ValueError("credit_balance_shard_missing")
            if sent_today + amount > cap:
                self._delete_credit_transfer_claim_tx(
                    transaction, sender_workspace_id, transfer_id
                )
                return "daily_limit", None
            available = sum(
                int(row[1]) - int(row[2]) - int(row[3]) for row in balance_rows
            )
            if available < amount:
                self._delete_credit_transfer_claim_tx(
                    transaction, sender_workspace_id, transfer_id
                )
                return "insufficient", None
            remaining = amount
            for shard, credits, usage, reserved in balance_rows:
                take = min(remaining, max(0, int(credits) - int(usage) - int(reserved)))
                if take:
                    if not debit_credit_shard(
                        transaction,
                        pt,
                        sender_workspace_id,
                        take,
                        shard=int(shard),
                    ):
                        raise RuntimeError("credit transfer debit guard lost")
                    remaining -= take
                if remaining == 0:
                    break
            if remaining:
                raise RuntimeError("credit transfer debit did not consume requested amount")
            self._credit_workspace_balance_tx(
                transaction,
                recipient_workspace_id,
                amount,
                now=occurred_at,
            )
            self._insert_credit_movement_tx(
                transaction,
                account_id=recipient_workspace_id,
                movement_id=transfer_id,
                kind="user_transfer_in",
                amount_microdollars=amount,
                counterparty_account_id=sender_workspace_id,
                created_at=occurred_at,
            )
            counter_body = _json_body({"amount": sent_today + amount})
            if counter is None:
                insert_entity_dml_at(
                    transaction, pt, "user_transfer_daily", counter_id, counter_body, occurred_at,
                )
            else:
                update_entity_body_dml(
                    transaction, pt, "user_transfer_daily", counter_id, counter_body, occurred_at,
                )
            return "accepted", outgoing

        return self._run_in_transaction(txn)

    def _delete_credit_transfer_claim_tx(
        self,
        transaction: Any,
        account_id: str,
        movement_id: str,
    ) -> None:
        deleted = transaction.execute_update(
            "DELETE FROM tr_credit_movement "
            "WHERE account_id=@account_id AND movement_id=@movement_id",
            params={"account_id": account_id, "movement_id": movement_id},
            param_types={
                "account_id": self._param_types.STRING,
                "movement_id": self._param_types.STRING,
            },
        )
        if deleted != 1:
            raise RuntimeError("credit transfer claim disappeared before rollback")

    def get_routable_payout_profile(
        self,
        user_id: str,
    ) -> RoutablePayoutProfile | None:
        return self._read_entity(
            ROUTABLE_PAYOUT_PROFILE_KIND,
            user_id,
            RoutablePayoutProfile,
        )

    def get_routable_payout_profile_by_company(
        self,
        routable_company_id: str,
    ) -> RoutablePayoutProfile | None:
        link = self._read_entity(
            ROUTABLE_PAYOUT_PROFILE_COMPANY_KIND,
            routable_company_id,
            dict,
        )
        if link is None:
            return None
        user_id = str(link.get("user_id") or "")
        return self.get_routable_payout_profile(user_id) if user_id else None

    def upsert_routable_payout_profile(
        self,
        profile: RoutablePayoutProfile,
    ) -> RoutablePayoutProfile:
        def txn(transaction: Any) -> RoutablePayoutProfile:
            company_link = self._read_entity_tx(
                transaction,
                ROUTABLE_PAYOUT_PROFILE_COMPANY_KIND,
                profile.routable_company_id,
                dict,
            )
            if company_link is not None and company_link.get("user_id") != profile.user_id:
                raise StoreConflict("Routable company is already linked to another user")
            previous = self._read_entity_tx(
                transaction,
                ROUTABLE_PAYOUT_PROFILE_KIND,
                profile.user_id,
                RoutablePayoutProfile,
            )
            if (
                previous is not None
                and previous.routable_company_id != profile.routable_company_id
            ):
                self._delete_entities_tx(
                    transaction,
                    ROUTABLE_PAYOUT_PROFILE_COMPANY_KIND,
                    [previous.routable_company_id],
                )
            self._write_entity_tx(
                transaction,
                ROUTABLE_PAYOUT_PROFILE_KIND,
                profile.user_id,
                profile,
            )
            self._write_entity_tx(
                transaction,
                ROUTABLE_PAYOUT_PROFILE_COMPANY_KIND,
                profile.routable_company_id,
                {"user_id": profile.user_id},
            )
            return profile

        return cast(RoutablePayoutProfile, self._run_in_transaction(txn))

    def reserve_earnings_cashout(
        self,
        cashout: EarningsCashout,
        *,
        idempotency_entity_id: str,
    ) -> tuple[str, EarningsCashout | None]:
        amount = self._positive_money_amount(cashout.amount_microdollars)
        entity_id = payout_entity_id(cashout.user_id, cashout.id)

        def txn(transaction: Any) -> tuple[str, EarningsCashout | None]:
            previous = self._read_entity_tx(
                transaction,
                EARNINGS_CASHOUT_IDEMPOTENCY_KIND,
                idempotency_entity_id,
                dict,
            )
            if previous is not None:
                if previous.get("fingerprint") != cashout.idempotency_fingerprint:
                    return "conflict", None
                existing = self._read_entity_tx(
                    transaction,
                    EARNINGS_CASHOUT_KIND,
                    payout_entity_id(
                        str(previous.get("user_id") or ""),
                        str(previous.get("payout_id") or ""),
                    ),
                    EarningsCashout,
                )
                if existing is None:
                    raise StoreConflict("cash-out idempotency record lost its payout")
                return "duplicate", existing
            if (
                self._read_entity_tx(
                    transaction,
                    EARNINGS_CASHOUT_KIND,
                    entity_id,
                    EarningsCashout,
                )
                is not None
            ):
                return "conflict", None
            external_link = self._read_entity_tx(
                transaction,
                EARNINGS_CASHOUT_EXTERNAL_KIND,
                cashout.external_id,
                dict,
            )
            if external_link is not None:
                return "conflict", None
            now = dt.datetime.now(dt.UTC).replace(microsecond=0)
            pt = self._param_types
            updated = transaction.execute_update(
                "UPDATE tr_earnings_balance "
                "SET total_transferred = total_transferred + @amount, updated_at=@now "
                "WHERE user_id=@user_id AND shard=0 "
                "AND (total_earned - total_transferred) >= @amount",
                params={"amount": amount, "now": now, "user_id": cashout.user_id},
                param_types={
                    "amount": pt.INT64,
                    "now": pt.TIMESTAMP,
                    "user_id": pt.STRING,
                },
            )
            if updated == 0:
                return "insufficient", None
            self._insert_credit_movement_tx(
                transaction,
                account_id=f"user:{cashout.user_id}",
                movement_id=f"earnings_cashout:{cashout.id}",
                kind="earnings_cashout_reserved",
                amount_microdollars=-amount,
                counterparty_account_id="routable",
                created_at=now,
            )
            insert_entity_dml_at(
                transaction,
                pt,
                EARNINGS_CASHOUT_KIND,
                entity_id,
                _json_body(cashout),
                now,
            )
            insert_entity_dml_at(
                transaction,
                pt,
                EARNINGS_CASHOUT_IDEMPOTENCY_KIND,
                idempotency_entity_id,
                _json_body(
                    {
                        "fingerprint": cashout.idempotency_fingerprint,
                        "payout_id": cashout.id,
                        "user_id": cashout.user_id,
                    }
                ),
                now,
            )
            insert_entity_dml_at(
                transaction,
                pt,
                EARNINGS_CASHOUT_EXTERNAL_KIND,
                cashout.external_id,
                _json_body(
                    {"user_id": cashout.user_id, "payout_id": cashout.id}
                ),
                now,
            )
            return "accepted", cashout

        return cast(
            tuple[str, EarningsCashout | None],
            self._run_in_transaction(txn),
        )

    def get_earnings_cashout(
        self,
        user_id: str,
        payout_id: str,
    ) -> EarningsCashout | None:
        return self._read_entity(
            EARNINGS_CASHOUT_KIND,
            payout_entity_id(user_id, payout_id),
            EarningsCashout,
        )

    def get_earnings_cashout_by_routable_payable(
        self,
        routable_payable_id: str,
    ) -> EarningsCashout | None:
        link = self._read_entity(
            EARNINGS_CASHOUT_PAYABLE_KIND,
            routable_payable_id,
            dict,
        )
        if link is None:
            return None
        user_id = str(link.get("user_id") or "")
        payout_id = str(link.get("payout_id") or "")
        return self.get_earnings_cashout(user_id, payout_id) if user_id and payout_id else None

    def get_earnings_cashout_by_external_id(
        self,
        external_id: str,
    ) -> EarningsCashout | None:
        link = self._read_entity(
            EARNINGS_CASHOUT_EXTERNAL_KIND,
            external_id,
            dict,
        )
        if link is None:
            return None
        user_id = str(link.get("user_id") or "")
        payout_id = str(link.get("payout_id") or "")
        return self.get_earnings_cashout(user_id, payout_id) if user_id and payout_id else None

    def list_earnings_cashouts(
        self,
        user_id: str,
        *,
        limit: int = 50,
    ) -> list[EarningsCashout]:
        return self._list_entities(
            EARNINGS_CASHOUT_KIND,
            cls=EarningsCashout,
            prefix=f"{user_id}#",
            limit=max(0, min(int(limit), 100)),
        )

    def mark_earnings_cashout(
        self,
        user_id: str,
        payout_id: str,
        *,
        state: str,
        routable_payable_id: str | None = None,
        routable_status: str | None = None,
        error_code: str | None = None,
        increment_attempts: bool = False,
    ) -> EarningsCashout | None:
        entity_id = payout_entity_id(user_id, payout_id)

        def txn(transaction: Any) -> EarningsCashout | None:
            existing = self._read_entity_tx(
                transaction,
                EARNINGS_CASHOUT_KIND,
                entity_id,
                EarningsCashout,
            )
            if existing is None:
                return None
            if increment_attempts and not existing.can_submit_payable():
                return existing
            payable_id = routable_payable_id or existing.routable_payable_id
            link: dict[str, Any] | None = None
            if payable_id:
                link = self._read_entity_tx(
                    transaction,
                    EARNINGS_CASHOUT_PAYABLE_KIND,
                    payable_id,
                    dict,
                )
                if link is not None and (
                    link.get("user_id") != user_id or link.get("payout_id") != payout_id
                ):
                    raise StoreConflict("Routable payable is already linked")
            balance_status = (
                "paid"
                if routable_status in ROUTABLE_PAID_STATUSES
                else existing.balance_status
            )
            balance_revision = existing.balance_revision
            if (
                existing.balance_status == "released"
                and routable_status in ROUTABLE_PENDING_STATUSES | ROUTABLE_PAID_STATUSES
            ):
                now = dt.datetime.now(dt.UTC).replace(microsecond=0)
                pt = self._param_types
                updated_rows = transaction.execute_update(
                    "UPDATE tr_earnings_balance "
                    "SET total_transferred = total_transferred + @amount, updated_at=@now "
                    "WHERE user_id=@user_id AND shard=0",
                    params={
                        "amount": existing.amount_microdollars,
                        "now": now,
                        "user_id": user_id,
                    },
                    param_types={
                        "amount": pt.INT64,
                        "now": pt.TIMESTAMP,
                        "user_id": pt.STRING,
                    },
                )
                if updated_rows != 1:
                    raise StoreConflict("cash-out earnings account is missing")
                balance_revision += 1
                balance_status = (
                    "paid" if routable_status in ROUTABLE_PAID_STATUSES else "reserved"
                )
                self._insert_credit_movement_tx(
                    transaction,
                    account_id=f"user:{user_id}",
                    movement_id=(
                        f"earnings_cashout_reinstated:{payout_id}:{balance_revision}"
                    ),
                    kind="earnings_cashout_reinstated",
                    amount_microdollars=-existing.amount_microdollars,
                    counterparty_account_id="routable",
                    created_at=now,
                )
            updated = dataclasses.replace(
                existing,
                state=state,
                balance_status=balance_status,
                routable_payable_id=payable_id,
                routable_status=routable_status or existing.routable_status,
                error_code=error_code,
                attempts=existing.attempts + int(increment_attempts),
                balance_revision=balance_revision,
                updated_at=iso_now(),
            )
            now = dt.datetime.now(dt.UTC).replace(microsecond=0)
            pt = self._param_types
            if (
                update_entity_body_dml(
                    transaction,
                    pt,
                    EARNINGS_CASHOUT_KIND,
                    entity_id,
                    _json_body(updated),
                    now,
                )
                != 1
            ):
                raise StoreConflict("cash-out disappeared during update")
            if payable_id and link is None:
                insert_entity_dml_at(
                    transaction,
                    pt,
                    EARNINGS_CASHOUT_PAYABLE_KIND,
                    payable_id,
                    _json_body({"user_id": user_id, "payout_id": payout_id}),
                    now,
                )
            return updated

        return cast(EarningsCashout | None, self._run_in_transaction(txn))

    def release_earnings_cashout(
        self,
        user_id: str,
        payout_id: str,
        *,
        state: str,
        routable_status: str | None = None,
        error_code: str | None = None,
    ) -> tuple[str, EarningsCashout | None]:
        validate_routable_release_status(routable_status)
        entity_id = payout_entity_id(user_id, payout_id)

        def txn(transaction: Any) -> tuple[str, EarningsCashout | None]:
            existing = self._read_entity_tx(
                transaction,
                EARNINGS_CASHOUT_KIND,
                entity_id,
                EarningsCashout,
            )
            if existing is None:
                return "not_found", None
            if existing.balance_status == "released":
                return "duplicate", existing
            if state == "rejected" and routable_status is None and not existing.can_release_rejected_create():
                return "unconfirmed", existing
            now = dt.datetime.now(dt.UTC).replace(microsecond=0)
            pt = self._param_types
            updated_rows = transaction.execute_update(
                "UPDATE tr_earnings_balance "
                "SET total_transferred = total_transferred - @amount, updated_at=@now "
                "WHERE user_id=@user_id AND shard=0 AND total_transferred >= @amount",
                params={
                    "amount": existing.amount_microdollars,
                    "now": now,
                    "user_id": user_id,
                },
                param_types={
                    "amount": pt.INT64,
                    "now": pt.TIMESTAMP,
                    "user_id": pt.STRING,
                },
            )
            if updated_rows != 1:
                raise StoreConflict("cash-out reservation exceeds transferred earnings")
            balance_revision = existing.balance_revision + 1
            updated = dataclasses.replace(
                existing,
                state=state,
                balance_status="released",
                routable_status=routable_status or existing.routable_status,
                error_code=error_code,
                balance_revision=balance_revision,
                updated_at=iso_now(),
            )
            self._insert_credit_movement_tx(
                transaction,
                account_id=f"user:{user_id}",
                movement_id=(
                    f"earnings_cashout_reversal:{payout_id}:{balance_revision}"
                ),
                kind="earnings_cashout_reversed",
                amount_microdollars=existing.amount_microdollars,
                counterparty_account_id="routable",
                created_at=now,
            )
            if (
                update_entity_body_dml(
                    transaction,
                    pt,
                    EARNINGS_CASHOUT_KIND,
                    entity_id,
                    _json_body(updated),
                    now,
                )
                != 1
            ):
                raise StoreConflict("cash-out disappeared during release")
            return "released", updated

        return cast(
            tuple[str, EarningsCashout | None],
            self._run_in_transaction(txn),
        )

    def ensure_earnings_account(self, user_id: str) -> None:
        def txn(transaction: Any) -> None:
            pt = self._param_types
            rows = list(
                transaction.execute_sql(
                    "SELECT user_id FROM tr_earnings_balance WHERE user_id=@user_id AND shard=0",
                    params={"user_id": user_id},
                    param_types={"user_id": pt.STRING},
                )
            )
            if rows:
                return
            now = dt.datetime.now(dt.UTC).replace(microsecond=0)
            transaction.execute_update(
                "INSERT INTO tr_earnings_balance "
                "(user_id, shard, total_earned, total_transferred, updated_at) "
                "VALUES (@user_id, 0, 0, 0, @now)",
                params={"user_id": user_id, "now": now},
                param_types={"user_id": pt.STRING, "now": pt.TIMESTAMP},
            )

        self._run_in_transaction(txn)

    def earnings_summary(
        self,
        user_id: str,
        *,
        allow_stale: bool = False,
    ) -> dict[str, int]:
        pt = self._param_types
        # Display callers may accept five seconds of staleness. The default is
        # strong because transfer POSTs return the just-committed balance (or
        # current insufficient-funds detail) from this same method.
        snapshot_options: dict[str, Any] = {}
        if allow_stale:
            snapshot_options["exact_staleness"] = dt.timedelta(seconds=5)
        with self._database.snapshot(**snapshot_options) as snapshot:
            rows = list(
                snapshot.execute_sql(
                    "SELECT total_earned, total_transferred "
                    "FROM tr_earnings_balance WHERE user_id=@user_id AND shard=0",
                    params={"user_id": user_id},
                    param_types={"user_id": pt.STRING},
                )
            )
        earned, transferred = (0, 0) if not rows else (int(rows[0][0]), int(rows[0][1]))
        return {
            "total_earned": earned,
            "total_transferred": transferred,
            "available": earned - transferred,
        }

    def list_credit_movements(
        self,
        account_id: str,
        *,
        kinds: list[str] | None = None,
        limit: int = 50,
        before: str | None = None,
    ) -> list[CreditMovement]:
        if kinds == []:
            return []
        pt = self._param_types
        where = "account_id=@account_id"
        params: dict[str, Any] = {
            "account_id": account_id,
            "limit": max(0, int(limit)),
        }
        param_types: dict[str, Any] = {
            "account_id": pt.STRING,
            "limit": pt.INT64,
        }
        if kinds is not None:
            where += " AND kind IN UNNEST(@kinds)"
            params["kinds"] = kinds
            param_types["kinds"] = pt.Array(pt.STRING)
        if before is not None:
            where += " AND created_at < @before"
            params["before"] = _parse_iso_timestamp(before)
            param_types["before"] = pt.TIMESTAMP
        # This is paginated ledger history and never authorizes a transfer.
        # Thirty seconds is imperceptible for history while keeping the read
        # local to a nearby Spanner replica.
        with self._database.snapshot(exact_staleness=dt.timedelta(seconds=30)) as snapshot:
            rows = list(
                snapshot.execute_sql(
                    "SELECT account_id, movement_id, kind, amount_microdollars, "  # noqa: S608 -- fixed clauses only.
                    "counterparty_account_id, custom_model_id, authorization_id, created_at "
                    "FROM tr_credit_movement@{FORCE_INDEX=tr_credit_movement_by_time} "
                    f"WHERE {where} ORDER BY created_at DESC, movement_id DESC "
                    "LIMIT @limit",
                    params=params,
                    param_types=param_types,
                )
            )
        return [
            CreditMovement(
                account_id=str(row[0]),
                movement_id=str(row[1]),
                kind=str(row[2]),
                amount_microdollars=int(row[3]),
                counterparty_account_id=None if row[4] is None else str(row[4]),
                custom_model_id=None if row[5] is None else str(row[5]),
                authorization_id=None if row[6] is None else str(row[6]),
                created_at=_iso_timestamp(row[7]),
            )
            for row in rows
        ]

    def custom_model_earnings_by_model(
        self,
        user_id: str,
        *,
        since: str,
    ) -> dict[str, int]:
        pt = self._param_types
        # A 30-day display aggregate does not gate payout or transfer logic.
        # One minute of staleness is small relative to its reporting window.
        with self._database.snapshot(exact_staleness=dt.timedelta(seconds=60)) as snapshot:
            rows = list(
                snapshot.execute_sql(
                    "SELECT custom_model_id, SUM(amount_microdollars) "
                    "FROM tr_credit_movement@{FORCE_INDEX=tr_credit_movement_by_time} "
                    "WHERE account_id=@account_id AND kind='custom_model_payout' "
                    "AND custom_model_id IS NOT NULL AND created_at>=@since "
                    "GROUP BY custom_model_id",
                    params={
                        "account_id": f"user:{user_id}",
                        "since": _parse_iso_timestamp(since),
                    },
                    param_types={"account_id": pt.STRING, "since": pt.TIMESTAMP},
                )
            )
        return {str(row[0]): int(row[1]) for row in rows}

    def get_lifetime_topup_microdollars(
        self,
        user_id: str,
        *,
        allow_stale: bool = False,
    ) -> int:
        pt = self._param_types
        # Display callers may accept five seconds of staleness. The default is
        # strong because verification gates and the lifetime-top-up backfill
        # read immediately before/after a durable increment.
        snapshot_options: dict[str, Any] = {}
        if allow_stale:
            snapshot_options["exact_staleness"] = dt.timedelta(seconds=5)
        with self._database.snapshot(**snapshot_options) as snapshot:
            rows = list(
                snapshot.execute_sql(
                    "SELECT total_microdollars FROM tr_user_lifetime_topup WHERE user_id=@user_id",
                    params={"user_id": user_id},
                    param_types={"user_id": pt.STRING},
                )
            )
        return 0 if not rows else int(rows[0][0])

    def add_lifetime_topup(
        self,
        user_id: str,
        amount_microdollars: int,
        event_id: str,
    ) -> bool:
        amount = self._positive_money_amount(amount_microdollars)

        def txn(transaction: Any) -> bool:
            if self._read_entity_tx(transaction, "stripe_event", event_id, dict) is not None:
                return False
            now = dt.datetime.now(dt.UTC).replace(microsecond=0)
            self._increment_lifetime_topup_tx(transaction, user_id, amount, now=now)
            insert_entity_dml_at(
                transaction,
                self._param_types,
                "stripe_event",
                event_id,
                _json_body(
                    {
                        "created_at": now.isoformat().replace("+00:00", "Z"),
                        "lifetime_topup_user_id": user_id,
                    }
                ),
                now,
            )
            return True

        return self._run_in_transaction(txn)

    def update_auto_refill_settings(
        self,
        workspace_id: str,
        *,
        enabled: bool,
        threshold_microdollars: int,
        amount_microdollars: int,
    ) -> CreditAccount | None:
        # Same rule as the in-memory store: no enabled threshold at or above
        # the amount, whoever the caller is (money.py).
        check_auto_refill_settings(
            enabled=enabled,
            threshold_microdollars=threshold_microdollars,
            amount_microdollars=amount_microdollars,
        )

        def txn(transaction: Any) -> CreditAccount | None:
            account = self._read_entity_tx(transaction, "credit", workspace_id, CreditAccount)
            if account is None:
                return None
            if enabled and not account.auto_refill_enabled:
                # Turning auto-refill back on is the owner asking to try the card again.
                lift_decline_stop(account, end_wait=True)
            account.auto_refill_enabled = enabled
            account.auto_refill_threshold_microdollars = max(0, threshold_microdollars)
            account.auto_refill_amount_microdollars = max(0, amount_microdollars)
            self._write_entity_tx(transaction, "credit", workspace_id, account)
            return account

        return self._run_in_transaction(txn)

    def set_stripe_customer(
        self,
        workspace_id: str,
        *,
        customer_id: str,
        payment_method_id: str | None = None,
        reset_declines: Literal["", "keep_wait", "now"] = "",
    ) -> CreditAccount | None:
        def txn(transaction: Any) -> CreditAccount | None:
            account = self._read_entity_tx(transaction, "credit", workspace_id, CreditAccount)
            if account is None:
                return None
            account.stripe_customer_id = customer_id
            if payment_method_id is not None:
                if reset_declines and payment_method_id != account.stripe_payment_method_id:
                    # The owner saved a different card: try automatic charges again.
                    lift_decline_stop(account, end_wait=reset_declines == "now")
                account.stripe_payment_method_id = payment_method_id
            self._write_entity_tx(transaction, "credit", workspace_id, account)
            return account

        return self._run_in_transaction(txn)

    def clear_stripe_payment_method(self, workspace_id: str) -> CreditAccount | None:
        def txn(transaction: Any) -> CreditAccount | None:
            account = self._read_entity_tx(transaction, "credit", workspace_id, CreditAccount)
            if account is None:
                return None
            account.stripe_payment_method_id = None
            account.auto_refill_enabled = False
            account.last_auto_refill_at = iso_now()
            account.last_auto_refill_status = "disabled:payment_method_removed"
            self._write_entity_tx(transaction, "credit", workspace_id, account)
            return account

        return self._run_in_transaction(txn)

    def claim_auto_refill(
        self, expected: CreditAccount, *, candidate: str, payload_hash: str,
    ) -> tuple[str, str | None]:
        ws = expected.workspace_id

        def txn(transaction: Any) -> tuple[str, str | None]:
            account = self._read_entity_tx(transaction, "credit", ws, CreditAccount)
            if not account:
                return "no_account", None
            current = self._read_entity_tx(transaction, "refill_claim", ws, RefillClaim)
            used = self._read_entity_tx(transaction, "refill_trigger", candidate, dict)
            # The balance the check compared (typed_refill_balance): what
            # open fast-path leases hold unspent is not counted as spent.
            # The leases are read first, in the order the fast-path auditor's
            # commit takes them, then the credit rows.
            held = self._lease_held_from(transaction, ws)
            credits, usage, reserved = self._refill_balance_from(transaction, ws, account)
            reserved -= held
            reason, claim = decide_claim(
                account, expected, (credits, usage, reserved), current,
                candidate=candidate, used=used is not None, payload_hash=payload_hash,
                now=refill_now(),
            )
            if claim:
                self._write_entity_tx(transaction, "refill_claim", ws, claim)
                if current is None or claim.key != current.key:
                    self._write_entity_tx(transaction, "refill_trigger", claim.key, {"workspace_id": ws})
                account.last_auto_refill_at = claim.dispatched_at
                account.last_auto_refill_status = "pending"
                self._write_entity_tx(transaction, "credit", ws, account)
            return reason, claim.key if claim else None

        return self._run_in_transaction(txn)

    def record_auto_refill_outcome(
        self,
        workspace_id: str,
        *,
        status: str,
        attempt_key: str | None = None,
    ) -> CreditAccount | None:
        def txn(transaction: Any) -> CreditAccount | None:
            account = self._read_entity_tx(transaction, "credit", workspace_id, CreditAccount)
            if account is None:
                return None
            current = self._read_entity_tx(transaction, "refill_claim", workspace_id, RefillClaim)
            changed, claim = record_result(
                account, current, key=attempt_key, status=status, stamp=iso_now(),
            )
            if changed:
                if claim:
                    self._write_entity_tx(transaction, "refill_claim", workspace_id, claim)
                self._write_entity_tx(transaction, "credit", workspace_id, account)
            return account

        return self._run_in_transaction(txn)

    def record_topup_failure(
        self,
        workspace_id: str,
        *,
        payment_intent_id: str | None,
        failure_event_created: int,
        failure_event_id: str | None,
        credit_amount_microdollars: int | None,
        credits_at_failure_microdollars: int,
        reason: str,
        initiating_user_id: str | None,
        initiating_user_invalid: bool = False,
        failed_at: str | None = None,
    ) -> TopupFailureNotice | None:
        stamp = failed_at or format_topup_failure_timestamp(failure_event_created)

        def txn(transaction: Any) -> TopupFailureNotice | None:
            existing = self._read_entity_tx(
                transaction, TOPUP_FAILURE_NOTICE_KIND, workspace_id, TopupFailureNotice
            )
            updated = apply_topup_failure_notice(
                existing,
                workspace_id,
                payment_intent_id=payment_intent_id,
                failure_event_created=failure_event_created,
                failure_event_id=failure_event_id,
                credit_amount_microdollars=credit_amount_microdollars,
                credits_at_failure_microdollars=credits_at_failure_microdollars,
                reason=reason,
                initiating_user_id=initiating_user_id,
                initiating_user_invalid=initiating_user_invalid,
                failed_at=stamp,
            )
            if updated is None:
                return None
            self._write_entity_tx(transaction, TOPUP_FAILURE_NOTICE_KIND, workspace_id, updated)
            return updated

        return self._run_in_transaction(txn)

    def record_topup_session_expired(
        self,
        workspace_id: str,
        *,
        payment_intent_id: str,
        now: dt.datetime,
        current_credits_microdollars: int,
    ) -> bool:
        def txn(transaction: Any) -> bool:
            existing = self._read_entity_tx(
                transaction, TOPUP_FAILURE_NOTICE_KIND, workspace_id, TopupFailureNotice
            )
            notice, changed, should_enqueue = apply_topup_session_expired(
                existing,
                workspace_id,
                payment_intent_id=payment_intent_id,
                now=now,
                current_credits_microdollars=current_credits_microdollars,
            )
            if changed:
                self._write_entity_tx(transaction, TOPUP_FAILURE_NOTICE_KIND, workspace_id, notice)
            return should_enqueue

        return self._run_in_transaction(txn)

    def get_topup_failure_notice(self, workspace_id: str) -> TopupFailureNotice | None:
        return self._read_entity(TOPUP_FAILURE_NOTICE_KIND, workspace_id, TopupFailureNotice)

    def claim_topup_failure_email(
        self,
        workspace_id: str,
        user_id: str,
        payment_intent_id: str,
        now: dt.datetime,
        *,
        expected_failure_event_id: str | None,
        expected_recipient_email: str,
    ) -> TopupFailureEmailClaim | None:
        def txn(transaction: Any) -> TopupFailureEmailClaim | None:
            notice = self._read_entity_tx(
                transaction, TOPUP_FAILURE_NOTICE_KIND, workspace_id, TopupFailureNotice
            )
            if not can_claim_topup_failure_notice(
                notice,
                payment_intent_id=payment_intent_id,
                expected_failure_event_id=expected_failure_event_id,
                user_id=user_id,
                now=now,
            ):
                return None
            workspace = self._read_entity_tx(transaction, "workspace", workspace_id, Workspace)
            if workspace is None or workspace.deleted:
                return None
            if not self._user_can_manage_tx(transaction, user_id, workspace_id):
                return None
            user = self._read_entity_tx(transaction, "user", user_id, User)
            if not topup_failure_recipient_eligible(user, expected_recipient_email):
                return None
            account = self._read_entity_tx(transaction, "credit", workspace_id, CreditAccount)
            if account is None:
                return None
            current_credits, _, _ = self._refill_balance_from(transaction, workspace_id, account)
            if not can_claim_topup_failure_notice(
                notice,
                payment_intent_id=payment_intent_id,
                expected_failure_event_id=expected_failure_event_id,
                user_id=user_id,
                now=now,
                current_credits_microdollars=current_credits,
            ):
                return None
            existing_user = self._read_entity_tx(
                transaction, TOPUP_FAILURE_EMAIL_USER_KIND, user_id, TopupFailureEmailUser
            )
            claimed = apply_topup_failure_email_claim(
                notice,
                existing_user,
                user_id,
                payment_intent_id,
                now,
                current_credits,
                expected_failure_event_id=expected_failure_event_id,
            )
            if claimed is None:
                return None
            updated_notice, updated_user, claim = claimed
            self._write_entity_tx(
                transaction, TOPUP_FAILURE_NOTICE_KIND, workspace_id, updated_notice
            )
            self._write_entity_tx(
                transaction, TOPUP_FAILURE_EMAIL_USER_KIND, user_id, updated_user
            )
            return claim

        from google.cloud.spanner_v1 import TransactionOptions

        # Optimistic: a courtesy email must not hold read locks that a payment,
        # refund or settlement would wait on. A conflicting commit aborts and
        # retries the claim instead.
        return self._run_in_transaction(
            txn,
            read_lock_mode=TransactionOptions.ReadWrite.ReadLockMode.OPTIMISTIC,
        )

    def release_topup_failure_email_claim(
        self,
        workspace_id: str,
        user_id: str,
        payment_intent_id: str,
        *,
        claim_token: str,
        previous_last_sent_at: str | None,
    ) -> None:
        def txn(transaction: Any) -> None:
            notice = self._read_entity_tx(
                transaction, TOPUP_FAILURE_NOTICE_KIND, workspace_id, TopupFailureNotice
            )
            existing_user = self._read_entity_tx(
                transaction, TOPUP_FAILURE_EMAIL_USER_KIND, user_id, TopupFailureEmailUser
            )
            updated_notice, updated_user = apply_topup_failure_email_release(
                notice,
                existing_user,
                workspace_id=workspace_id,
                payment_intent_id=payment_intent_id,
                claim_token=claim_token,
                previous_last_sent_at=previous_last_sent_at,
            )
            if updated_notice is not None:
                self._write_entity_tx(
                    transaction, TOPUP_FAILURE_NOTICE_KIND, workspace_id, updated_notice
                )
            if updated_user is not None:
                self._write_entity_tx(
                    transaction, TOPUP_FAILURE_EMAIL_USER_KIND, user_id, updated_user
                )

        self._run_in_transaction(txn)

    def reserve(
        self,
        workspace_id: str,
        key_hash: str,
        amount_microdollars: int,
        *,
        idempotency_key: str | None = None,
        key_reserved_microdollars: int | None = None,
    ) -> Reservation:
        raise RuntimeError(
            "legacy JSON reserve path removed (C1); direct inference requires the memory store"
        )

    def settle(self, reservation_id: str, actual_microdollars: int) -> None:
        raise RuntimeError(
            "legacy JSON settle path removed (C1); direct inference requires the memory store"
        )

    def refund(self, reservation_id: str) -> None:
        raise RuntimeError(
            "legacy JSON refund path removed (C1); direct inference requires the memory store"
        )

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
        created_at: str | None = None,
    ) -> GatewayAuthorization:
        return self.api_keys.create_gateway_authorization(
            workspace_id=workspace_id,
            key_hash=key_hash,
            model_id=model_id,
            provider=provider,
            usage_type=usage_type,
            estimated_microdollars=estimated_microdollars,
            credit_reservation_id=credit_reservation_id,
            key_reserved_microdollars=key_reserved_microdollars,
            authorization_id=authorization_id,
            requested_model_id=requested_model_id,
            candidate_model_ids=candidate_model_ids,
            region=region,
            endpoint_id=endpoint_id,
            candidate_endpoint_ids=candidate_endpoint_ids,
            idempotency_key=idempotency_key,
            tags=tags,
            idempotency_fingerprint=idempotency_fingerprint,
            app_id=app_id,
            app_markup_basis_points=app_markup_basis_points,
            receipt_fee_basis_points=receipt_fee_basis_points,
            rampart_fee_basis_points=rampart_fee_basis_points,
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
            settlement=settlement,
            pricing_snapshot=pricing_snapshot,
            candidate_tariffs=candidate_tariffs,
            stage_d_reason=stage_d_reason,
            expires_at=expires_at,
            deferred_cap_microdollars=deferred_cap_microdollars,
            invocation_nonce=invocation_nonce,
            gateway_request_id=gateway_request_id,
            expected_pause_epoch=expected_pause_epoch,
            created_at=created_at,
            trust_eligibility_enabled=bool(self.trust_settings is not None and self.trust_settings.spend_lease_trust_eligibility_enabled),
        )

    def _get_gateway_authorization(
        self,
        authorization_id: str,
        *,
        require_reservation_match: bool = False,
    ) -> GatewayAuthorization | None:
        # Settlement and durable-outbox recovery consume this state. A stale
        # authorization could replay terminal work, so this point read is strong.
        with self._database.snapshot() as snapshot:
            typed = read_gateway_authorization(
                snapshot,
                self._param_types,
                authorization_id,
                require_reservation_match=require_reservation_match,
            )
        if typed is not None:
            return typed
        return self.api_keys.get_gateway_authorization(authorization_id)

    def get_gateway_authorization(self, authorization_id: str) -> GatewayAuthorization | None:
        return self._get_gateway_authorization(authorization_id)

    def get_gateway_authorization_by_gateway_request_id(
        self, gateway_request_id: str
    ) -> GatewayAuthorization | None:
        # The evidence endpoint is deliberately a strong indexed read. A stale
        # 404 after settlement would make the cross-repository gate report a
        # false failure, while scanning one row per request is not viable.
        with self._database.snapshot(multi_use=True) as snapshot:
            return read_gateway_authorization_by_gateway_request_id(
                snapshot,
                self._param_types,
                gateway_request_id,
            )

    def heartbeat_gateway_typed(self, **kwargs: Any) -> Any:
        from trusted_router.storage_gcp_stage_d import heartbeat_gateway_atomic

        return heartbeat_gateway_atomic(
            self._database,
            self._param_types,
            **kwargs,
        )

    def get_gateway_authorization_by_idempotency_key(
        self, workspace_id: str, key_hash: str, idempotency_key: str
    ) -> GatewayAuthorization | None:
        return self.api_keys.get_gateway_authorization_by_idempotency_key(
            workspace_id, key_hash, idempotency_key,
            trust_eligibility_enabled=bool(self.trust_settings is not None and self.trust_settings.spend_lease_trust_eligibility_enabled),
        )

    def mark_gateway_authorization_settled(self, authorization_id: str) -> None:
        self.api_keys.mark_gateway_authorization_settled(authorization_id)

    def finalize_gateway_authorization(
        self,
        authorization_id: str,
        *,
        success: bool,
        actual_microdollars: int,
        selected_usage_type: UsageType | str,
        generation: Generation | None = None,
    ) -> bool:
        raise RuntimeError("legacy JSON finalize path removed (C1); use typed finalize on Spanner")

    # ── Typed-column billing (Step 3): thin wrappers over storage_gcp_authorize.
    # The atomic conditional-DML authorize/settle engine. Routes select this by
    # typed-store capability; the legacy cohort/denylist brake is gone after C1.
    def authorize_gateway_atomic(self, **kwargs: Any) -> dict:
        from trusted_router.storage_gcp_authorize import authorize_atomic

        return authorize_atomic(self._database, self._param_types, trust_settings=self.trust_settings, **kwargs)

    def typed_finalize_gateway(self, **kwargs: Any) -> dict:
        from trusted_router.storage_gcp_authorize import typed_finalize_atomic

        kwargs.setdefault(
            "operational_analytics_outbox",
            getattr(self, "_operational_analytics_outbox", None),
        )
        kwargs.setdefault(
            "persist_generation_record",
            getattr(self, "_generation_records_enabled", False),
        )
        if getattr(self.trust_settings, "async_settle_protection", False):
            kwargs.setdefault("async_fence", True)
        frozen = kwargs.get("authorization")
        with self._credit_row_gate(
            getattr(frozen, "workspace_id", None), "frozen_finalize",
            writes_credit_row=self._holds_credit(frozen),
        ):
            return typed_finalize_atomic(self._database, self._param_types, **kwargs)

    def typed_finalize_gateway_authorization(
        self,
        authorization_id: str,
        *,
        success: bool,
        actual_microdollars: int,
        selected_usage_type: UsageType | str,
        generation: Generation | None = None,
        user_model_payout: UserModelPayout | None = None,
        app_markup_payout: AppMarkupPayout | None = None,
        custom_model_markup_payout: CustomModelMarkupPayout | None = None,
    ) -> bool:
        return self.typed_finalize_gateway_authorization_result(
            authorization_id,
            success=success,
            actual_microdollars=actual_microdollars,
            selected_usage_type=selected_usage_type,
            generation=generation,
            user_model_payout=user_model_payout,
            app_markup_payout=app_markup_payout,
            custom_model_markup_payout=custom_model_markup_payout,
        ).finalized

    def typed_finalize_gateway_authorization_result(
        self,
        authorization_id: str,
        *,
        success: bool,
        actual_microdollars: int,
        selected_usage_type: UsageType | str,
        generation: Generation | None = None,
        user_model_payout: UserModelPayout | None = None,
        app_markup_payout: AppMarkupPayout | None = None,
        custom_model_markup_payout: CustomModelMarkupPayout | None = None,
        settle_outbox_done: tuple[str, str] | None = None,
        authorization_snapshot: GatewayAuthorization | None = None,
        defer_post_commit: Callable[..., None] | None = None,
    ) -> TypedFinalizeResult:
        """Route-facing typed settle: same contract as
        finalize_gateway_authorization, with explicit activity-index status.

        The billing transaction atomically commits the bounded generation row
        and ClickHouse delivery intent. A false ``activity_indexed`` leaves the
        durable settle outbox pending for a no-double-charge repair replay.
        ``defer_post_commit`` registers optional post-commit analytics for bounded executor
        submission after the HTTP reply; it must not execute the task inline.
        Without it, direct callers and repair workers retain synchronous writes.
        """
        from trusted_router.storage_gcp_authorize import SettleOutcome, typed_finalize_atomic

        # Only trusted, request-local inputs may replace this point read. Never
        # use this snapshot as a terminal-state/claim guard: typed_finalize_atomic
        # must still arbitrate reservation and authorization writes in T3.
        authorization = (
            copy.deepcopy(authorization_snapshot)
            if authorization_snapshot is not None
            else self.get_gateway_authorization(authorization_id)
        )
        if authorization is not None and authorization.id != authorization_id:
            raise ValueError("authorization inputs do not match authorization_id")
        if authorization is None or authorization.credit_reservation_id is None:
            return TypedFinalizeResult(finalized=False, activity_indexed=False)
        actual_usage_type = UsageType.coerce(selected_usage_type)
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
        authorization.record_finalization(
            success=success,
            actual_microdollars=actual_microdollars,
            selected_usage_type=actual_usage_type,
            generation=generation,
        )
        # Preserve the frozen legacy call shape when the feature is disabled.
        async_options: dict[str, Any] = (
            {"async_fence": True} if getattr(self.trust_settings, "async_settle_protection", False) else {}
        )
        # The gate's wait is before the clock: spanner_ms stays time in Spanner.
        with self._credit_row_gate(
            authorization.workspace_id, "finalize",
            writes_credit_row=self._holds_credit(authorization),
        ):
            spanner_start = time.perf_counter()
            result = typed_finalize_atomic(
                self._database,
                self._param_types,
                **async_options,
                reservation_id=authorization.credit_reservation_id,
                authorization_id=authorization_id,
                success=success,
                actual_micro=actual_microdollars,
                settled_usage_type=str(actual_usage_type),
                now=dt.datetime.now(dt.UTC),
                authorization=authorization,
                auth_body_settled=_json_body(authorization),
                generation_writes=generation_writes,
                generation=generation,
                persist_generation_record=getattr(
                    self,
                    "_generation_records_enabled",
                    False,
                ),
                operational_analytics_outbox=getattr(
                    self,
                    "_operational_analytics_outbox",
                    None,
                ),
                user_model_payout=user_model_payout,
                app_markup_payout=app_markup_payout,
                custom_model_markup_payout=custom_model_markup_payout,
                settle_outbox_done=settle_outbox_done,
            )
            spanner_ms = (time.perf_counter() - spanner_start) * 1000
        if result["outcome"] == SettleOutcome.ERROR:
            raise RuntimeError("typed finalize failed: release row-count != 1")
        if result["outcome"] == SettleOutcome.SETTLED:
            post_commit_ms = 0.0
            activity_indexed = bool(result.get("activity_durable", generation is None))
            if success and generation is not None:
                post_commit_start = time.perf_counter()
                if getattr(self, "_operational_analytics_outbox", None) is None:
                    # Without S20 there is no durable activity delivery to wait
                    # for. Keep the legacy repair/result contract synchronous.
                    activity_indexed = self.generation_store.index_after_commit(generation)
                elif defer_post_commit is not None:
                    # S24 has committed generation + S20. The HTTP route passes
                    # a bounded post-response submitter; workers/direct callers retain
                    # synchronous behavior. Freeze the payload for deferred use.
                    defer_post_commit(
                        self.generation_store.post_commit_analytics_safely,
                        copy.deepcopy(generation),
                    )
                else:
                    self.generation_store.post_commit_analytics(generation)
                post_commit_ms = (time.perf_counter() - post_commit_start) * 1000
            # Splits the settle-path finalize_ms hotspot (2026-07-05 investigation)
            # into the authoritative Spanner transaction and best-effort
            # post-commit analytics. Their latency never changes settle success.
            # attempts counts only OUTER wrapper retries; Spanner's own internal
            # Aborted retries are invisible, so attempts>1 is definitive severe
            # contention while attempts==1 does not rule out absorbed contention.
            log.info(
                # Keep index_ms for log-query compatibility. It now measures
                # optional post-commit analytics (or their scheduling), not
                # durable delivery.
                "typed finalize timing authorization_id=%s spanner_ms=%.1f "
                "index_ms=%.1f attempts=%d",
                authorization_id,
                spanner_ms,
                post_commit_ms,
                result.get("attempts", 1),
            )
            return TypedFinalizeResult(
                finalized=True,
                activity_indexed=activity_indexed,
                request_record_typed=bool(result.get("request_record_typed")),
                outbox_marked=result.get("outbox_marked"),
            )
        return TypedFinalizeResult(
            finalized=False,
            activity_indexed=False,
        )  # already_settled / not_found

    leased_replay_reservation_mismatches: int = 0

    def _record_leased_replay_reservation_mismatch(
        self,
        *,
        workspace_id: str,
        authorization_id: str,
        scope_reservation_id: str | None,
        stored_reservation_id: str | None,
    ) -> None:
        with _LEASED_REPLAY_MISMATCH_LOCK:
            self.leased_replay_reservation_mismatches = (
                getattr(self, "leased_replay_reservation_mismatches", 0) + 1
            )
        log.error(
            "authorization replay reservation mismatch workspace_id=%s "
            "authorization_id=%s scope_reservation_id=%s stored_reservation_id=%s",
            workspace_id,
            authorization_id,
            scope_reservation_id,
            stored_reservation_id,
        )

    def _read_checked_replay_authorization(
        self,
        *,
        workspace_id: str,
        authorization_id: str,
        scope_reservation_id: str | None,
        commit_could_be_sent: bool = True,
    ) -> GatewayAuthorization | None:
        """Read a replayed authorization strictly and verify its typed column,
        payload, and idempotency scope all name the same reservation."""
        try:
            stored = self._get_gateway_authorization(
                authorization_id,
                require_reservation_match=True,
            )
        except AuthorizationDataError as data_exc:
            self._record_leased_replay_reservation_mismatch(
                workspace_id=workspace_id,
                authorization_id=authorization_id,
                scope_reservation_id=scope_reservation_id,
                stored_reservation_id=None,
            )
            raise LeasedOutcomeUnknown(
                authorization_id,
                reason="replay_reservation_mismatch",
                commit_could_be_sent=commit_could_be_sent,
            ) from data_exc
        if stored is None:
            return None
        if not scope_reservation_id or stored.credit_reservation_id != scope_reservation_id:
            self._record_leased_replay_reservation_mismatch(
                workspace_id=workspace_id,
                authorization_id=authorization_id,
                scope_reservation_id=scope_reservation_id,
                stored_reservation_id=stored.credit_reservation_id,
            )
            raise LeasedOutcomeUnknown(
                authorization_id,
                reason="replay_reservation_mismatch",
                commit_could_be_sent=commit_could_be_sent,
            )
        return stored

    def _authorize_gateway_leased(
        self,
        *,
        build_authorization: Any,
        authorization_id: str | None,
        workspace_id: str,
        key_hash: str,
        idempotency_key: str | None,
        idempotency_fingerprint: str | None,
        reservation_usage_type: str,
        expires_at: Any,
        fastpath_envelope: str,
        fastpath_end_of_life: str | None,
        fastpath_lease_id: str | None = None,
        fastpath_mark: Callable[[GatewayAuthorization], str | None] | None = None,
        fastpath_reservation_id: str | None = None,
        created_at: dt.datetime | None,
        window_decision: Any,
    ) -> tuple[Any, GatewayAuthorization | None]:
        """The pilot's authorize (docs/design/fast-admission-pilot.md): one
        transaction inserting the typed authorization row, with the lease's
        envelope in its payload, and a reservation row that holds nothing
        (credit 0, key 0) and carries the idempotency scope: the one scope
        today's path claims, so a replay of the key on either path, the
        enclave's retry after a lost answer, a client's, the pilot on or off,
        answers the stored authorization as today's does, REPLAY or
        IDEMPOTENCY_MISMATCH by fingerprint, and two attempts at once
        conflict on the scope's unique index. The caller gives back the
        hold it took for a replay; a conflict with this attempt's own rows
        (a commit the client ran again after losing the first answer) is
        no replay but this authorization, ACCEPTED with its hold kept. Any
        other failure once a commit could have been sent reads our row back
        the same way: ACCEPTED if our row landed and is not settled,
        LeasedOutcomeUnknown (hold kept) otherwise; a failure before then is
        raised, and the caller gives the hold back. The
        row expires as today's does. Abandoned with no terminal, it is ended
        as its lease ended it: the lease's owner releases the hold uncharged,
        or reaps its last heartbeat, once its end of life and the owner's
        grace have passed, and the leased rows' pass
        (settle_outbox_drain.reconcile_expired_leases) asks and records that.
        A pending or dead outbox intent keeps that pass off it; the leased
        finalize claims it with the records.
        """
        from google.api_core.exceptions import AlreadyExists

        from trusted_router.services import fastpath_marks
        from trusted_router.storage_gcp_authorize import (
            AuthorizeOutcome,
            AuthorizeVerdict,
            _LeaseRefused,
        )
        from trusted_router.storage_gcp_batch_dml import execute_batch_dml
        from trusted_router.storage_gcp_counter_dml import (
            read_reservation_by_idempotency,
            reservation_insert_statement,
        )
        from trusted_router.storage_gcp_keys import _gateway_authorization_idempotency_index_id
        from trusted_router.storage_gcp_request_records import (
            check_lease_admit_tx,
            gateway_authorization_insert_statement,
        )

        if self.request_record_write_mode != "typed":
            raise RuntimeError("a leased authorization needs the typed request record")
        if authorization_id is None:
            raise ValueError("a leased authorization needs its id up front")
        scope = (
            _gateway_authorization_idempotency_index_id(workspace_id, key_hash, idempotency_key)
            if idempotency_key is not None
            else None
        )
        pt = self._param_types

        def replay(*, commit_could_be_sent: bool) -> tuple[Any, GatewayAuthorization | None] | None:
            if scope is None:
                return None
            with self._database.snapshot() as snapshot:
                existing = read_reservation_by_idempotency(snapshot, pt, scope)
            if existing is None:
                return None
            if existing["idempotency_fingerprint"] != idempotency_fingerprint:
                return AuthorizeVerdict(AuthorizeOutcome.IDEMPOTENCY_MISMATCH, rate_limit=window_decision), None
            existing_auth_id = str(existing["authorization_id"])
            scope_reservation_id = (
                str(existing["reservation_id"])
                if existing["reservation_id"] is not None
                else None
            )
            stored = self._read_checked_replay_authorization(
                workspace_id=workspace_id,
                authorization_id=existing_auth_id,
                scope_reservation_id=scope_reservation_id,
                commit_could_be_sent=commit_could_be_sent,
            )
            if stored is None:
                return None
            return AuthorizeVerdict(AuthorizeOutcome.REPLAY, rate_limit=window_decision), stored

        replayed = replay(commit_could_be_sent=False)
        if replayed is not None:
            return replayed
        when = created_at if created_at is not None else dt.datetime.now(dt.UTC)
        # Made for this attempt too, where its caller told the lease of it.
        reservation_id = fastpath_reservation_id or str(uuid.uuid4())
        authorization = build_authorization(authorization_id, reservation_id)
        authorization.fastpath_envelope = fastpath_envelope
        authorization.fastpath_end_of_life = fastpath_end_of_life
        authorization.created_at = when.isoformat().replace("+00:00", "Z")
        if fastpath_mark is not None and fastpath_lease_id is not None:
            authorization.lease_mark = fastpath_mark(authorization)
            authorization.lease_id = fastpath_lease_id if authorization.lease_mark is not None else None
        expires_at = fastpath_marks.reservation_expires_at(
            authorization, default=expires_at,
        )
        # Whether a run of the callback has finished its statements. The
        # client sends a commit only after a run returns, so until one has,
        # nothing of ours can have applied and a failure is the request's
        # alone. Once one has, a commit may have applied whatever the error
        # (a lost answer, a resent commit refused, a code that leaves the
        # outcome open), and a later run's error proves nothing about it. One
        # failure does: a run can finish its statements and still send no
        # commit (the call's RPC budget spent first), and says so
        # (commit_never_sent): then only the runs before it count. The lease
        # guard reads first in each run, so the same mark decides its
        # refusals and its failed reads: before any run finished its
        # statements they are the request's alone, and the caller gives the
        # hold back; after one has, an earlier run's commit may have applied
        # before a census raised admit_floor or the lease retired, so our row
        # is read back before deciding.
        commit_could_be_sent = earlier_commit_could_be_sent = False

        def txn(transaction: Any) -> None:
            nonlocal commit_could_be_sent, earlier_commit_could_be_sent
            earlier_commit_could_be_sent = commit_could_be_sent
            if fastpath_lease_id is not None:
                refusal = check_lease_admit_tx(
                    transaction,
                    pt,
                    workspace_id=workspace_id,
                    lease_id=fastpath_lease_id,
                    created_at=when,
                )
                if refusal is not None:
                    raise _LeaseRefused(refusal)
            statements = [
                reservation_insert_statement(
                    pt,
                    reservation_id=reservation_id,
                    workspace_id=workspace_id,
                    key_hash=key_hash,
                    ws_shard=UNSHARDED,
                    credit_shard=UNSHARDED,
                    key_shard=UNSHARDED,
                    credit_reserved_micro=0,
                    key_reserved_micro=0,
                    hold_usage_type=reservation_usage_type,
                    authorization_id=authorization_id,
                    idempotency_scope=scope,
                    idempotency_fingerprint=idempotency_fingerprint,
                    expires_at=expires_at,
                ),
                gateway_authorization_insert_statement(
                    pt, authorization, created_at=when, lease_id=fastpath_lease_id,
                ),
            ]
            execute_batch_dml(transaction, statements, [(1,)] * len(statements))
            commit_could_be_sent = True

        def own_row() -> GatewayAuthorization | None:
            """This attempt's authorization, if a commit of ours applied: the
            row under our id that names the reservation this call wrote (a
            fresh id no other insert writes) and is not settled, as Go's
            own-id check reads it (docs/design/fast-admission-e2-decide.md
            section 8.4). A leased authorization is a typed row only, so one
            strong read of it, not get_gateway_authorization's fallback to
            the legacy entity store, which cannot hold our row and whose
            failure would keep the hold of an attempt that lost. The read is
            strict: a row whose typed reservation_id and payload
            credit_reservation_id disagree, or whose payload cannot be read,
            is not known to be ours. A read that fails, or a row the strict
            read refuses, leaves the outcome unknown: LeasedOutcomeUnknown,
            and the caller keeps the hold, as for any outcome not known.
            """
            try:
                with self._database.snapshot() as snapshot:
                    landed = read_gateway_authorization(
                        snapshot, pt, authorization_id, require_reservation_match=True,
                    )
            except Exception as read_exc:
                raise LeasedOutcomeUnknown(authorization_id) from read_exc
            if landed is None or landed.credit_reservation_id != reservation_id or landed.settled:
                return None
            return landed

        try:
            run_in_transaction_with_retry(self._database, txn, transaction_tag="tr_authorize_leased")
        except _LeaseRefused as refused:
            if not commit_could_be_sent:
                # No run finished its statements, so nothing of ours applied:
                # the refusal answers, and the caller gives the hold back.
                return AuthorizeVerdict(refused.outcome, rate_limit=window_decision), None
            landed = own_row()
            if landed is None:
                raise LeasedOutcomeUnknown(authorization_id) from refused
            return AuthorizeVerdict(AuthorizeOutcome.ACCEPTED, rate_limit=window_decision), landed
        except AlreadyExists:
            # Either our own rows, landed by a run of the callback before
            # this one whose commit applied (this run's inserts meet what it
            # wrote), or the scope's row of another attempt (a concurrent
            # one, on either path), landed first. Our own rows are this
            # authorization, admitted: it goes on, keeping its hold (Go's
            # Landed). Another attempt's row answers as a replay, and the
            # caller gives this hold back; our insert can never apply
            # beside it. Before any commit could be sent, the row is not ours,
            # so a failed checked replay lets the caller release this attempt's
            # fresh hold; after the mark, our own row may exist, so it stays.
            if commit_could_be_sent:
                landed = own_row()
                if landed is not None:
                    return AuthorizeVerdict(AuthorizeOutcome.ACCEPTED, rate_limit=window_decision), landed
            replayed = replay(commit_could_be_sent=commit_could_be_sent)
            if replayed is None:
                raise
            return replayed
        except Exception as exc:
            if not commit_could_be_sent or commit_never_sent(exc) and not earlier_commit_could_be_sent:
                # No commit was sent, so nothing of ours applied: the caller
                # gives the hold back (a transient error answers 503). This
                # covers a failed lease guard read too.
                raise
            # A commit may have applied, so its outcome is unknown, whatever
            # the error: a deadline or a lost answer can follow a commit that
            # applied, or one still in flight; the client resends a commit
            # whose stream broke, and a resend refused (NotFound,
            # FailedPrecondition, PermissionDenied, Unauthenticated) may
            # follow a first commit that applied; Spanner answers UNKNOWN
            # when it has lost track of a commit's outcome (read to learn
            # it, its Commit reference says); and a run of the callback
            # after a lost answer may fail on its own, its lease guard read
            # included. Go reads back or answers Unknown for all of these
            # (docs/design/fast-admission-e2-decide.md section 8.4). A row of
            # ours read back is this authorization, admitted. No row proves
            # nothing (a read does not fence a commit that lands after it),
            # nor does a row that is not ours, nor a read that fails (the
            # route's budget spent at a deadline): the caller keeps the hold,
            # which a row that lands uses; otherwise the lease's owner
            # releases it uncharged after its end of life and grace.
            landed = own_row()
            if landed is None:
                raise LeasedOutcomeUnknown(authorization_id) from exc
            return AuthorizeVerdict(AuthorizeOutcome.ACCEPTED, rate_limit=window_decision), landed
        return AuthorizeVerdict(AuthorizeOutcome.ACCEPTED, rate_limit=window_decision), authorization

    def extend_reservation_expiry(self, reservation_id: str, until: dt.datetime) -> bool:
        """A leased stream's row whose disposition the lease has not given
        yet expires again at `until` (docs/design/fast-admission-streams.md
        section 6.4), never sooner than it would: the reaper's next pass asks
        again, and its scan is not filled by rows it can only leave. The
        renewal is the heartbeat's own statement. True when the open row was
        found."""
        pt = self._param_types

        def extend(transaction: Any) -> int:
            return int(transaction.execute_update(
                "UPDATE tr_reservation SET expires_at=GREATEST(expires_at,@renewed_expires_at) "
                "WHERE reservation_id=@rid AND settled=false",
                params={"rid": reservation_id, "renewed_expires_at": until},
                param_types={"rid": pt.STRING, "renewed_expires_at": pt.TIMESTAMP},
            ))

        return run_in_transaction_with_retry(self._database, extend, transaction_tag="tr_leased_reap_extend") == 1

    def _leased_key_usage_shard_count(self, key_hash: str) -> int:
        from trusted_router.storage_gcp_leased_key_usage import (
            CACHE_INIT_LOCK,
            LeasedKeyUsageShardCache,
        )

        # Lazy initialization also supports stores constructed without __init__.
        with CACHE_INIT_LOCK:
            cache = getattr(self, "_leased_key_usage_counts", None)
            if cache is None:
                cache = LeasedKeyUsageShardCache()
                self._leased_key_usage_counts = cache
        return int(cache.get(key_hash, lambda: self._read_leased_key_usage_shard_count(key_hash)))

    def _read_leased_key_usage_shard_count(self, key_hash: str) -> int:
        from trusted_router.storage_gcp_io import spanner_rpc_deadline
        from trusted_router.storage_gcp_leased_key_usage import READ_DEADLINE_SECONDS

        # The cache separately bounds the caller's wait, including SDK session
        # checkout. The independent read gets a longer budget and no retries.
        with spanner_rpc_deadline(time.monotonic() + READ_DEADLINE_SECONDS):
            with self._database.snapshot(exact_staleness=dt.timedelta(seconds=5)) as snapshot:
                key = self._read_entity_from(
                    snapshot, "api_key", key_hash, ApiKey,
                    timeout=READ_DEADLINE_SECONDS,
                )
        if key is None:
            raise ValueError("leased key configuration missing")
        return key_usage_shard_count(key)

    @staticmethod
    def _zero_reap_generation(authorization_id: str, generation: Generation) -> Generation:
        """Bind a zero-reap settle's generation id to the authorization at zero cost."""
        from trusted_router.storage_models import generation_id_for_authorization

        return dataclasses.replace(
            generation,
            id=generation_id_for_authorization(authorization_id),
            total_cost_microdollars=0,
            app_markup_microdollars=0,
            custom_model_markup_microdollars=0,
        )

    def _zero_reap_record_outboxes(self) -> tuple[Any, Any | None]:
        """Return the activity and optional benchmark outboxes needed for zero-reap records."""
        persist_generation = bool(getattr(self, "_generation_records_enabled", False))
        activity_outbox = getattr(self, "_operational_analytics_outbox", None)
        if activity_outbox is not None and not callable(
            getattr(activity_outbox, "activity_insert_statement", None)
        ):
            activity_outbox = None
        if not persist_generation or activity_outbox is None:
            raise StoreUnavailable("zero-reap settle recording capability unavailable")
        benchmark_outbox = self.generation_store.analytics_outbox
        if benchmark_outbox is not None and not callable(
            getattr(benchmark_outbox, "enqueue_statement", None)
        ):
            benchmark_outbox = None
        return activity_outbox, benchmark_outbox

    def _zero_reap_settle_record_statements(
        self,
        generation: Generation,
        *,
        terminal_at: dt.datetime,
        activity_outbox: Any,
        benchmark_outbox: Any | None,
    ) -> list[DmlStatement]:
        """Build the generation, activity and benchmark inserts for a zero-reap settle.

        Shared by settle-first and settle-after-mark paths so both orders write
        the exact same records and enforce the same outbox capability checks.
        """
        from trusted_router.storage_gcp_generation_records import generation_insert_statement

        benchmark = self.generation_store.benchmark_sample(generation)
        if benchmark is not None and benchmark_outbox is None:
            raise StoreUnavailable("zero-reap settle recording capability unavailable")
        statements: list[DmlStatement] = [
            generation_insert_statement(self._param_types, generation, terminal_at=terminal_at),
            activity_outbox.activity_insert_statement(generation),
        ]
        if benchmark is not None and benchmark_outbox is not None:
            statements.append(benchmark_outbox.enqueue_statement(benchmark))
        return statements

    def typed_finalize_leased_result(
        self,
        authorization_id: str,
        *,
        success: bool,
        actual_microdollars: int,
        selected_usage_type: UsageType | str,
        generation: Generation | None = None,
        authorization_snapshot: GatewayAuthorization | None = None,
        refund_benchmark: ProviderBenchmarkSample | None = None,
        mark_intent: str | None = None,
        outcome: str | None = None,
        start_retention: bool = False,
        unless_intent: bool = False,
        zero_reap: bool = False,
        reap_snapshot: Any | None = None,
    ) -> tuple[TypedFinalizeResult, GatewayAuthorization] | None:
        """The pilot's finalize: the records of a terminal whose money the
        fast path booked (docs/design/fast-admission-pilot.md). ONE commit
        marks the authorization settled with its finalization facts, writes
        the generation record, the activity row and the benchmark, and
        resolves the pending settle-outbox intent of kind `mark_intent` (the
        route's own; the drain resolves its row itself afterwards), which
        arms retention on the authorization and its zero-hold scope row as
        the outbox does; it claims the zero-hold scope row (when present),
        releases no credit or key hold, books no credit usage and pays no
        markup, since the lease did the booking and the pilot's cohort has
        no markups. It books the charge to the key's usage and window
        counters, as today's settle does for a key that held nothing (the
        design's §4.6 has the auditor do this once the control plane leaves
        the hot path). None when the authorization is not a leased one or is
        settled already (the caller answers the stored disposition). Raises
        LeasedAuthorizationSettled when another terminal of the hold commits
        between that read and this commit.

        `outcome` reaped_snapshot records a lease's reap of a stream's last
        snapshot from `reap_snapshot` (counts, endpoint and charge), never from
        the row's heartbeat fields; the key books the charge, as the reaper's
        booking does.

        `zero_reap` stamps `zero_reap_at` with the commit timestamp as the last
        touch of `tr_gateway_authorization` in the transaction. It records only
        the refund and the mark and takes no `generation` (raises `ValueError`
        if given one); a settle writes its zero-cost records separately through
        `typed_record_zero_reap_settle`.

        `start_retention` is for a caller with no intent to resolve, the
        reaper's reconcile: the commit starts both rows' retention, as an
        intent's resolution does, unless an intent of theirs is pending or
        dead, whose resolution then does.

        `unless_intent` is the reaper's too: an intent of the authorization's
        that is pending or dead, read in the commit's own transaction, writes
        these records itself, so nothing is written and the answer is None.
        The reaper's scan passes over such a row, but an intent can be written
        after the scan; without this its apply would find the row settled and
        park."""
        from trusted_router.services.fastpath_settle import compose_leased_finalization
        from trusted_router.storage_gcp_authorize import (
            _log_missing_key_releases,
            _release_key_or_skip_deleted,
        )
        from trusted_router.storage_gcp_batch_dml import execute_batch_dml
        from trusted_router.storage_gcp_counter_dml import (
            claim_reservation_statement,
            complete_reservation_retention,
        )
        from trusted_router.storage_gcp_generation_records import generation_insert_statement
        from trusted_router.storage_gcp_request_records import (
            complete_gateway_authorization_retention,
            gateway_authorization_settled_statement,
            gateway_authorization_zero_reap_mark_statement,
            read_gateway_authorization,
        )
        from trusted_router.storage_gcp_settle_outbox import GUARD_COUNT_SQL, mark_done_unleased_tx

        actual_usage_type = UsageType.coerce(selected_usage_type)
        if zero_reap and (
            success
            or int(actual_microdollars) != 0
            or actual_usage_type != UsageType.CREDITS
            or generation is not None
            or outcome not in (None, "refunded")
            or reap_snapshot is not None
        ):
            raise ValueError("zero_reap requires an uncharged Credits refund with no generation")
        if reap_snapshot is not None and (outcome != "reaped_snapshot" or not success):
            raise ValueError("reap_snapshot is only valid for a reaped_snapshot finalize")

        authorization = (
            authorization_snapshot
            if authorization_snapshot is not None
            else self.get_gateway_authorization(authorization_id)
        )
        if authorization is None or authorization.id != authorization_id:
            return None
        if authorization.fastpath_envelope is None or authorization.settled:
            return None
        activity_outbox = getattr(self, "_operational_analytics_outbox", None)
        if activity_outbox is not None and not callable(
            getattr(activity_outbox, "activity_insert_statement", None)
        ):
            activity_outbox = None
        if outcome == "reaped_snapshot" and success and generation is None:
            if reap_snapshot is None:
                raise ValueError("reaped_snapshot leased finalize requires reap_snapshot")
            if int(actual_microdollars) != int(reap_snapshot.charge):
                raise ValueError("reaped_snapshot actual_microdollars must match reap_snapshot.charge")
            from trusted_router.storage_gcp_authorize import snapshot_generation

            generation = snapshot_generation(authorization, snapshot=reap_snapshot)
        now = dt.datetime.now(dt.UTC)
        composed = compose_leased_finalization(
            authorization,
            success=success,
            actual_microdollars=actual_microdollars,
            selected_usage_type=selected_usage_type,
            generation=generation,
            outcome=outcome,
            refund_benchmark=refund_benchmark,
        )
        authorization = composed.authorization
        actual_usage_type = composed.usage_type
        generation = composed.generation
        benchmark = composed.benchmark
        benchmark_outbox = self.generation_store.analytics_outbox
        pt = self._param_types
        persist_generation = bool(getattr(self, "_generation_records_enabled", False))
        # The key's usage, by the settled usage type as today's settle books
        # it; a refund books nothing. The scope row holds nothing on the key
        # and records shard zero. Pick the usage shard before the transaction;
        # retries reuse it, and a removed shard uses the existing zero fallback.
        key_usage = composed.key_usage
        key_shard = (
            leased_key_usage_shard(
                authorization_id, self._leased_key_usage_shard_count(authorization.key_hash),
            )
            if key_usage > 0 else UNSHARDED
        )
        key_release = {
            "reservation_id": authorization.credit_reservation_id,
            "key_hash": authorization.key_hash,
            "key_reserved_micro": 0,
            "key_shard": key_shard,
        }
        missing_key_releases: list[dict[str, Any]] = []
        batch_lost_auth_guard = False

        def txn(transaction: Any) -> bool:
            nonlocal batch_lost_auth_guard
            batch_lost_auth_guard = False
            missing_key_releases.clear()
            if unless_intent:
                outstanding = list(transaction.execute_sql(
                    GUARD_COUNT_SQL, params={"aid": authorization_id}, param_types={"aid": pt.STRING},
                ))
                if int(outstanding[0][0]) > 0:
                    return False
            first_count: list[int] = []

            def _record_first_count(actual: Sequence[int]) -> None:
                if actual:
                    first_count.append(actual[0])

            statements: list[DmlStatement] = [gateway_authorization_settled_statement(pt, authorization)]
            counts: list[tuple[int, ...]] = [(1,)]
            if authorization.credit_reservation_id:
                # The scope row, holding nothing, claimed with the records so
                # it is terminal with them; its retention the done-mark's.
                statements.append(claim_reservation_statement(
                    pt, str(authorization.credit_reservation_id), actual_micro=0,
                    settled_usage_type=str(actual_usage_type), defer_retention=True,
                ))
                counts.append((1,))
            if success and generation is not None:
                if persist_generation:
                    statements.append(generation_insert_statement(pt, generation, terminal_at=now))
                    counts.append((1,))
                if activity_outbox is not None:
                    statements.append(activity_outbox.activity_insert_statement(generation))
                    counts.append((1,))
            if benchmark is not None and benchmark_outbox is not None:
                statements.append(benchmark_outbox.enqueue_statement(benchmark))
                counts.append((1,))
            try:
                execute_batch_dml(
                    transaction, statements, counts, check_prefix=_record_first_count,
                )
            except Exception as exc:
                batch_lost_auth_guard = (
                    bool(first_count)
                    and first_count[0] == 0
                    and (is_precondition_error(exc) or is_duplicate_key_error(exc))
                )
                raise
            if key_usage > 0:
                _count, warning = _release_key_or_skip_deleted(
                    transaction, pt, key_release, key_usage,
                    book_to_byok=composed.book_to_byok,
                )
                if warning is not None:
                    missing_key_releases.append(warning)
            if mark_intent is not None:
                # The route's pending intent, resolved in this commit, and
                # with it retention on the authorization and its zero-hold
                # scope reservation as the outbox keeps it: armed only once
                # no sibling intent is outstanding. The drain's row is its
                # own to mark, afterwards, by the same rule.
                if not mark_done_unleased_tx(
                    transaction, pt, authorization_id=authorization_id, intent_kind=mark_intent,
                ):
                    raise RuntimeError(f"leased finalize found no pending {mark_intent} intent")
            elif start_retention:
                # Guarded by the intents as the outbox's own resolution is:
                # with one outstanding these touch nothing.
                if authorization.credit_reservation_id:
                    complete_reservation_retention(
                        transaction, pt, str(authorization.credit_reservation_id), terminal_at=now,
                    )
                complete_gateway_authorization_retention(transaction, pt, authorization_id, terminal_at=now)
            if zero_reap:
                # Last write to tr_gateway_authorization so no later statement
                # reads the table after storing a commit timestamp.
                mark_sql, mark_params, mark_types = gateway_authorization_zero_reap_mark_statement(
                    pt, authorization_id,
                )
                if transaction.execute_update(mark_sql, params=mark_params, param_types=mark_types) != 1:
                    raise RuntimeError("leased finalize failed to stamp zero_reap_at")
            return True

        try:
            if not run_in_transaction_with_retry(self._database, txn, transaction_tag="tr_settle_leased"):
                return None
        except Exception as lost:
            if batch_lost_auth_guard:
                with self._database.snapshot() as snapshot:
                    live = read_gateway_authorization(snapshot, pt, authorization_id)
                if live is not None and live.settled:
                    if live.zero_reap_at is not None:
                        raise ZeroReapAuthorizationSettled(live) from None
                    raise LeasedAuthorizationSettled(live) from lost
            raise
        _log_missing_key_releases({"missing_key_releases": list(missing_key_releases)})
        return (
            TypedFinalizeResult(finalized=True, activity_indexed=True, request_record_typed=True),
            authorization,
        )

    def typed_record_zero_reap_settle(
        self,
        authorization_id: str,
        *,
        generation: Generation,
        mark_intent: str | None = None,
        intent_payload_hash: str | None = None,
        expected_lease_owner: str | None = None,
        expected_intent_inputs: tuple[Any, ...] | None = None,
        now: dt.datetime | None = None,
    ) -> tuple[TypedFinalizeResult, GatewayAuthorization] | None:
        """Write a delayed settle's zero-cost records on a zero-reaped row.

        One transaction reads the live row, always reads the settle outbox
        intent (rebuilding the generation from any pending intent's current
        validated body while keeping permission to mark done separate),
        updates the authorization under the SQL guard (settled=true,
        zero_reap_at IS NOT NULL, finalized_generation_id IS NULL), and writes
        the generation, activity row, benchmark sample and matching unleased
        pending intent done-mark. Leaves out the settled=false update, the
        scope row claim and key usage. Returns None and writes nothing when the
        guard does not match.
        """
        from trusted_router.services.fastpath_settle import let_in
        from trusted_router.services.settle_outbox_apply import frozen_generation_for_row
        from trusted_router.storage_errors import (
            ZeroReapAsyncIntentPresent,
            ZeroReapIntentConflict,
            ZeroReapIntentLeaseLost,
            ZeroReapIntentSuperseded,
        )
        from trusted_router.storage_gcp_batch_dml import execute_batch_dml
        from trusted_router.storage_gcp_request_records import (
            gateway_authorization_zero_reap_settle_statement,
            read_gateway_authorization,
        )
        from trusted_router.storage_gcp_settle_outbox import (
            _iso_now as outbox_iso_now,
        )
        from trusted_router.storage_gcp_settle_outbox import (
            frozen_intent_inputs,
            intent_lease_active,
            mark_done_unleased_tx,
            read_settle_outbox_row,
        )

        if mark_intent not in (None, "settle"):
            raise ValueError(
                f"typed_record_zero_reap_settle only supports mark_intent='settle', got {mark_intent!r}"
            )
        mark_settle_intent = mark_intent == "settle"

        recorded = self._zero_reap_generation(authorization_id, generation)
        activity_outbox, benchmark_outbox = self._zero_reap_record_outboxes()
        timestamp = now if now is not None else dt.datetime.now(dt.UTC)
        pt = self._param_types

        def txn(transaction: Any) -> tuple[GatewayAuthorization, bool | None] | None:
            live = read_gateway_authorization(transaction, pt, authorization_id)
            if (
                live is None
                or not live.settled
                or live.zero_reap_at is None
                or live.finalized_generation_id is not None
            ):
                return None
            outbox_marked: bool | None = False if mark_settle_intent else None
            should_mark_done = False
            effective_recorded = recorded
            existing_intent = read_settle_outbox_row(
                transaction, pt, authorization_id=authorization_id, intent_kind="settle",
            )
            if (
                existing_intent is not None
                and expected_lease_owner is None
                and live.lease_mark is not None
                and existing_intent.status != "release_approved"
                and (not let_in(live, existing_intent) or existing_intent.status != "pending")
            ):
                # An older process's, at what its row never let in, or with nothing
                # more to do for it: a marked row's settle writes its own records.
                existing_intent = None
            if existing_intent is None:
                if expected_lease_owner is not None:
                    raise ZeroReapIntentLeaseLost()
            else:
                if intent_payload_hash is not None:
                    if (
                        existing_intent.async_version != 1
                        or existing_intent.payload_hash != intent_payload_hash
                    ):
                        raise ZeroReapIntentConflict(
                            "Settlement intent already exists with a different payload"
                        )
                elif expected_lease_owner is not None and existing_intent.async_version == 1:
                    raise ZeroReapIntentConflict(
                        "Settlement intent already exists with a different payload"
                    )
                if existing_intent.status == "release_approved":
                    raise ZeroReapIntentConflict("Settlement intent has been abandoned")
                if expected_lease_owner is not None:
                    check_now = (
                        (now if now.tzinfo is not None else now.replace(tzinfo=dt.UTC))
                        if now is not None
                        else dt.datetime.fromisoformat(outbox_iso_now().replace("Z", "+00:00"))
                    )
                    if (
                        existing_intent.status != "pending"
                        or existing_intent.lease_owner != expected_lease_owner
                        or not intent_lease_active(existing_intent, check_now)
                    ):
                        raise ZeroReapIntentLeaseLost()
                    if (
                        expected_intent_inputs is not None
                        and frozen_intent_inputs(existing_intent) != expected_intent_inputs
                    ) or (live.lease_mark is not None and not let_in(live, existing_intent)):
                        raise ZeroReapIntentSuperseded(existing_intent)
                elif intent_payload_hash is not None:
                    if (
                        existing_intent.status == "pending"
                        and expected_intent_inputs is not None
                        and frozen_intent_inputs(existing_intent) != expected_intent_inputs
                    ):
                        raise ZeroReapIntentSuperseded(existing_intent)
                    should_mark_done = (
                        mark_settle_intent
                        and existing_intent.status == "pending"
                        and existing_intent.lease_owner is None
                    )
                else:
                    if existing_intent.async_version == 1:
                        raise ZeroReapAsyncIntentPresent(existing_intent)
                    if (
                        existing_intent.status == "pending"
                        and expected_intent_inputs is not None
                        and frozen_intent_inputs(existing_intent) != expected_intent_inputs
                    ):
                        raise ZeroReapIntentSuperseded(existing_intent)
                    should_mark_done = (
                        mark_settle_intent
                        and existing_intent.async_version is None
                        and existing_intent.status == "pending"
                        and existing_intent.lease_owner is None
                    )
                if existing_intent.status == "pending":
                    try:
                        rebuilt = frozen_generation_for_row(live, existing_intent)
                    except OverflowError as unkept:  # a time that has no whole number of milliseconds
                        if live.lease_mark is None:
                            raise
                        raise _unkept_generation(authorization_id) from unkept
                    if rebuilt is None:
                        raise StoreUnavailable(
                            "Pending settlement intent body is invalid"
                        )
                    effective_recorded = self._zero_reap_generation(authorization_id, rebuilt)
            if live.lease_mark is not None and not fits_a_row(vars(effective_recorded)):
                # Whichever settle it is made of: this one, or the one before it.
                raise _unkept_generation(authorization_id)
            statements = self._zero_reap_settle_record_statements(
                effective_recorded,
                terminal_at=timestamp,
                activity_outbox=activity_outbox,
                benchmark_outbox=benchmark_outbox,
            )
            updated_auth = copy.deepcopy(live)
            updated_auth.record_zero_reap_generation(effective_recorded)
            sql, params, types = gateway_authorization_zero_reap_settle_statement(pt, updated_auth)
            if transaction.execute_update(sql, params=params, param_types=types) != 1:
                return None
            execute_batch_dml(transaction, statements, [(1,)] * len(statements))
            if should_mark_done and mark_settle_intent:
                outbox_marked = mark_done_unleased_tx(
                    transaction, pt, authorization_id=authorization_id, intent_kind="settle",
                )
            return updated_auth, outbox_marked

        committed = run_in_transaction_with_retry(
            self._database, txn, transaction_tag="tr_settle_zero_reap",
        )
        if committed is None:
            return None
        updated, outbox_marked = committed
        return (
            TypedFinalizeResult(
                finalized=True,
                activity_indexed=activity_outbox is not None,
                request_record_typed=True,
                outbox_marked=outbox_marked,
            ),
            updated,
        )

    def typed_settle_one_commit_result(
        self,
        authorization_id: str,
        *,
        settle_intent: SettleOutboxRow,
        success: bool,
        actual_microdollars: int,
        selected_usage_type: UsageType | str,
        generation: Generation | None = None,
        user_model_payout: UserModelPayout | None = None,
        app_markup_payout: AppMarkupPayout | None = None,
        custom_model_markup_payout: CustomModelMarkupPayout | None = None,
        authorization_snapshot: GatewayAuthorization | None = None,
        refund_benchmark: ProviderBenchmarkSample | None = None,
        intent_initial_delay_seconds: int = 0,
    ) -> TypedFinalizeResult | None:
        """Enqueue + finalize + done-mark (+ benchmark) in ONE read-write commit.

        The happy path of the durable settle: the intent row is written already
        resolved, in the transaction that claims the reservation, books the
        exact holds (credit then key, row-count asserted) and makes the activity
        durable. One commit replaces the enqueue commit, the finalize commit and
        the post-response benchmark commit.

        Returns the finalize result when that commit landed. Returns None when
        the one-commit shape does not apply (legacy request records, activity not
        durable in-commit, outbox table absent, no local typed reservation) or
        declined before committing anything (reservation missing or already
        claimed, typed authorization absent or terminal, intent already
        recorded, release row-count failure). Raises on any other failure,
        including an abort that outlived its retries, a deadline, or a commit
        whose outcome is unknown. For both None and an exception the caller runs
        the durable two-commit settle, except that a transient store error
        followed by an enqueue that inserts the intent leaves the charge to the
        drain (``settle_contention_defers_to_drain``); its durability is never
        weaker than before this path existed:

        * Declined or definitely not committed: the fallback is exactly today's
          flow (durable pending enqueue, then finalize, drain on failure).
        * Committed, but reported as a failure (unknown outcome): the claim is
          first-writer-wins (``UPDATE tr_reservation ... WHERE settled=false``),
          so the fallback finalize claims 0 rows and books nothing. Its enqueue
          finds the committed ``done`` row (ALREADY_EXISTS, refresh fenced on
          ``status='pending'``) and reports it terminal; the refill attachment
          already rode in that row. Any intent row created after the commit (a
          sibling refund, or a pending row a later delivery enqueues) drains to
          a replay: the drain's finalize also claims 0 rows and only re-derives
          ``done`` (ALREADY_SETTLED_WITH_CHARGE), never a second charge.
        """
        from google.api_core.exceptions import AlreadyExists

        from trusted_router.storage_gcp_authorize import (
            ONE_COMMIT_SETTLE_BUDGET_SECONDS,
            OneCommitSettleDeclined,
            SettleOutcome,
            _outbox_table_available,
            typed_finalize_atomic,
        )

        activity_outbox = getattr(self, "_operational_analytics_outbox", None)
        if self.request_record_write_mode != "typed":
            # Rolling legacy authorizations live in tr_entities; the speculative
            # shape cannot settle them, so do not spend an attempt finding out.
            return None
        if activity_outbox is not None and not callable(
            getattr(activity_outbox, "activity_insert_statement", None)
        ):
            return None
        if success and generation is not None and activity_outbox is None:
            # Without in-commit activity durability a done row would hide a
            # pending repair; the two-commit flow keeps the row pending instead.
            return None
        if settle_intent.intent_kind != ("settle" if success else "refund"):
            raise ValueError("settle_intent intent_kind does not match success")
        authorization = (
            copy.deepcopy(authorization_snapshot)
            if authorization_snapshot is not None
            else self.get_gateway_authorization(authorization_id)
        )
        if authorization is not None and authorization.id != authorization_id:
            raise ValueError("authorization inputs do not match authorization_id")
        if (
            authorization is None
            or authorization.credit_reservation_id is None
            or authorization.settlement != "local"
            or settle_intent.reservation_id != authorization.credit_reservation_id
        ):
            return None

        gate_wait_seconds = 0.0

        @spanner_rpc_budget(ONE_COMMIT_SETTLE_BUDGET_SECONDS)
        def attempt() -> dict[str, Any] | None:
            nonlocal gate_wait_seconds
            if not _outbox_table_available(self._database, self._param_types):
                return None
            actual_usage_type = UsageType.coerce(selected_usage_type)
            assert authorization is not None
            authorization.record_finalization(
                success=success,
                actual_microdollars=actual_microdollars,
                selected_usage_type=actual_usage_type,
                generation=generation,
            )
            benchmark = (
                self.generation_store.benchmark_sample(generation)
                if success and generation is not None
                else refund_benchmark if not success else None
            )
            benchmark_outbox = self.generation_store.analytics_outbox
            async_options: dict[str, Any] = (
                {"async_fence": True} if getattr(self.trust_settings, "async_settle_protection", False) else {}
            )
            # Waiting for the workspace's turn spends this attempt's budget,
            # never more than a quarter of it; the commit is the same either way.
            with self._credit_row_gate(
                authorization.workspace_id, "settle_one_commit",
                writes_credit_row=self._holds_credit(authorization),
            ) as turn:
                gate_wait_seconds = turn.wait_seconds
                return cast(dict[str, Any], typed_finalize_atomic(
                    self._database,
                    self._param_types,
                    **async_options,
                    reservation_id=str(authorization.credit_reservation_id),
                    authorization_id=authorization_id,
                    success=success,
                    actual_micro=actual_microdollars,
                    settled_usage_type=str(actual_usage_type),
                    now=dt.datetime.now(dt.UTC),
                    outbox_available=True,
                    authorization=authorization,
                    auth_body_settled=_json_body(authorization),
                    # The one-commit shape never takes the legacy-record branch.
                    generation_writes=[],
                    generation=generation,
                    persist_generation_record=getattr(self, "_generation_records_enabled", False),
                    operational_analytics_outbox=activity_outbox,
                    user_model_payout=user_model_payout,
                    app_markup_payout=app_markup_payout,
                    custom_model_markup_payout=custom_model_markup_payout,
                    settle_outbox_intent=settle_intent,
                    intent_initial_delay_seconds=intent_initial_delay_seconds,
                    benchmark_statement=(
                        benchmark_outbox.enqueue_statement(benchmark)
                        if benchmark is not None and benchmark_outbox is not None
                        else None
                    ),
                ))

        spanner_start = time.perf_counter()
        try:
            result = attempt()
        except OneCommitSettleDeclined as declined:
            log.info(
                "one-commit settle declined authorization_id=%s reason=%s",
                authorization_id,
                declined.reason,
            )
            return None
        except AlreadyExists:
            # The intent is already recorded (an earlier delivery's enqueue);
            # the two-commit flow refreshes or replays it.
            log.info(
                "one-commit settle declined authorization_id=%s reason=intent_exists",
                authorization_id,
            )
            return None
        if result is None:
            return None
        if result.get("outcome") != SettleOutcome.SETTLED:  # pragma: no cover - raises instead
            raise RuntimeError(f"one-commit settle returned {result.get('outcome')!r}")
        log.info(
            "typed finalize timing authorization_id=%s spanner_ms=%.1f "
            "index_ms=%.1f attempts=%d",
            authorization_id,
            # Time in Spanner: the wait for the workspace's turn is not part.
            (time.perf_counter() - spanner_start - gate_wait_seconds) * 1000,
            0.0,
            result.get("attempts", 1),
        )
        return TypedFinalizeResult(
            finalized=True,
            activity_indexed=True,
            request_record_typed=bool(result.get("request_record_typed")),
            outbox_marked=bool(result.get("outbox_marked")),
        )

    def authorize_gateway_typed(
        self,
        *,
        workspace_id: str,
        key_hash: str,
        authorization_id: str | None = None,
        estimate: int,
        reservation: int | None = None,
        has_credit_candidate: bool,
        reservation_usage_type: UsageType | str,
        model_id: str,
        provider: str,
        requested_model_id: str | None,
        candidate_model_ids: list[str],
        region: str | None,
        endpoint_id: str | None,
        candidate_endpoint_ids: list[str],
        idempotency_key: str | None,
        idempotency_fingerprint: str | None,
        app_id: str = "",
        app_markup_basis_points: int = 0,
        receipt_fee_basis_points: int = 0,
        rampart_fee_basis_points: int = 0,
        app_owner_user_id: str = "",
        key_usage_shards: int = 1,
        skip_key_limit: bool = False,
        speculate_key_limit: bool = True,
        strict_budget: bool = False,
        strict_budget_alert_only: bool = False,
        tags: dict[str, str] | None = None,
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
        expires_at: Any = None,
        window_limits: dict[str, int] | None = None,
        video_pricing_snapshot: str | None = None,
        pricing_snapshot: str | None = None,
        candidate_tariffs: str | None = None,
        stage_d_reason: str | None = None,
        stage_d_prompt_tokens: int | None = None,
        stage_d_max_output_tokens: int | None = None,
        stage_d_boot_kid: str | None = None,
        peanut_open_ms: int | None = None,
        invocation_nonce: str | None = None,
        gateway_request_id: str | None = None,
        created_at: dt.datetime | None = None,
        fastpath_envelope: str | None = None,
        fastpath_end_of_life: str | None = None,
        fastpath_lease_id: str | None = None,
        fastpath_mark: Callable[[GatewayAuthorization], str | None] | None = None,
        fastpath_reservation_id: str | None = None,
        lease_headroom_503: bool = False,
        lease_headroom_floor: int = 0,
    ) -> tuple[str, GatewayAuthorization | None]:
        """Route-facing typed authorize. Runs the atomic conditional-DML authorize
        (holds + reservation + gateway_authorization DML-insert) and returns
        (outcome, authorization). outcome in accepted/replay/insufficient_credits/
        key_limit_exceeded/key_missing/idempotency_mismatch, or
        "key_window_limit_exceeded:<daily|weekly|monthly>" when a per-window cap
        blocked (see authorize_atomic's window_limits contract).

        `lease_headroom_503` (fastpath_lease_headroom_503) answers
        lease_headroom instead of insufficient_credits when the credit rows
        cannot cover the hold but the fast path's live leases hold enough that
        the balance would (docs/design/fast-admission-and-batched-settlement.md
        section 4.4): the route answers it 503 with Retry-After. The
        per-process insufficient-credit memory keeps the workspace, as for a
        402, so its later requests are answered from the precheck's lock-free
        snapshot, which re-reads the rows and the leases on every hit and
        answers 503 while leases hold the shortfall, 402 once the balance is
        exhausted, and lets the request through once the headroom is back.
        Off, nothing is read for it and every answer is as before.

        `lease_headroom_floor` (fastpath_lease_headroom_503_floor_micro, the
        fast path nodes' floor) keeps lease_headroom for a workspace the fast
        path can still fund: one whose headroom, counting what its leases
        hold, is under the floor is answered insufficient_credits, as with
        `lease_headroom_503` off, and the verdict carries the amounts read
        (AuthorizeVerdict.lease_under_floor). Zero compares nothing. It
        changes which refusal is returned and nothing else: both write no
        row and hold nothing, and both keep the workspace remembered."""
        if fastpath_envelope is None and fastpath_lease_id is not None:
            raise ValueError("fastpath_lease_id requires fastpath_envelope")
        from trusted_router.storage_gcp_authorize import (
            EXHAUSTED,
            HEADROOM,
            LEASE_HELD,
            AuthorizeOutcome,
            authorize_atomic,
            bounded_credit_shard_candidates,
            credit_exhaustion_precheck,
            key_lifetime_cap_precheck,
        )
        from trusted_router.storage_gcp_keys import (
            _gateway_authorization_idempotency_index_id,
        )

        usage = UsageType.coerce(reservation_usage_type)
        # The credit counters take the reservation (the credit hold); the key
        # caps, windows and counters take the estimate (a key cap counts
        # outstanding spend ceilings); the authorization row keeps the
        # estimate (the spend ceiling).
        hold = estimate if reservation is None else reservation
        key_counter_shards = key_usage_shard_count({"usage_shard_count": key_usage_shards})
        key_shard_candidates = randomized_credit_shards(key_counter_shards)
        scope = (
            _gateway_authorization_idempotency_index_id(workspace_id, key_hash, idempotency_key)
            if idempotency_key is not None
            else None
        )

        built_authorizations: dict[str, GatewayAuthorization] = {}

        def build_authorization(
            authorization_id: str,
            reservation_id: str,
        ) -> GatewayAuthorization:
            existing = built_authorizations.get(authorization_id)
            if existing is not None:
                if existing.credit_reservation_id != reservation_id:
                    # A cold-path retry can race an already-committed attempt
                    # after the route's pre-transaction idempotency probe was
                    # removed. Do not let the fresh reservation reach the hold
                    # DML with an authorization object tied to the old hold.
                    # The typed signal below rebuilds once, then the atomic
                    # transaction's idempotency guard returns the winner.
                    raise _AuthorizationReplay(authorization_id)
                return existing
            built = GatewayAuthorization(
                id=authorization_id,
                workspace_id=workspace_id,
                key_hash=key_hash,
                model_id=model_id,
                provider=provider,
                usage_type=usage,
                estimated_microdollars=estimate,
                credit_reservation_id=reservation_id,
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
                user_model_prompt_price_microdollars_per_m=(
                    user_model_prompt_price_microdollars_per_m
                ),
                user_model_completion_price_microdollars_per_m=(
                    user_model_completion_price_microdollars_per_m
                ),
                user_model_owner_user_id=user_model_owner_user_id,
                additional_cost_reservation_microdollars=additional_cost_reservation_microdollars,
                native_batch_eligible=native_batch_eligible,
                video_pricing_snapshot=video_pricing_snapshot,
                heartbeat_seq=0 if pricing_snapshot is not None else None,
                pricing_snapshot=pricing_snapshot,
                # The fast path's nodes write a leased row member by member as this does.
                candidate_tariffs=candidate_tariffs if fastpath_envelope is None else None,
                stage_d_reason=stage_d_reason,
                stage_d_prompt_tokens=stage_d_prompt_tokens,
                stage_d_max_output_tokens=stage_d_max_output_tokens,
                stage_d_boot_kid=stage_d_boot_kid,
                invocation_nonce=invocation_nonce,
                gateway_request_id=gateway_request_id,
            )
            if (peanut_open_ms is not None and fastpath_envelope is None
                    and self.request_record_write_mode == "typed"):
                from trusted_router.peanut_open import prepare_opening

                prepare_opening(built, peanut_open_ms)
            built_authorizations[authorization_id] = built
            return built

        def build_body(authorization_id: str, reservation_id: str) -> str:
            return _json_body(build_authorization(authorization_id, reservation_id))

        window_decision = None
        if window_limits and not strict_budget:
            # Lock-free snapshot check BEFORE the DML-only transaction (keeps
            # the authorize txn free of shared reads on the hot row — the
            # deadlock shape the typed migration removed). Replay-safe: an
            # existing same-fingerprint reservation passes through to the txn.
            from trusted_router.storage_gcp_authorize import (
                AuthorizeVerdict,
                key_window_limit_decision,
            )

            window_decision = key_window_limit_decision(
                self._database,
                self._param_types,
                key_hash=key_hash,
                estimate=estimate,
                window_limits=window_limits,
                shard_count=key_counter_shards,
                idempotency_scope=scope,
                idempotency_fingerprint=idempotency_fingerprint,
            )
            if window_decision is not None and not window_decision.allowed:
                # WHICH window rides as an outcome suffix so the
                # (outcome, authorization) tuple shape stays unchanged; the
                # gateway route splits on ':'.
                return (
                    AuthorizeVerdict(
                        f"{AuthorizeOutcome.KEY_WINDOW_LIMIT_EXCEEDED}:{window_decision.window}",
                        rate_limit=window_decision,
                    ),
                    None,
                )

        if not skip_key_limit and key_hash in self._lifetime_cap_exhausted_keys:
            cap_verdict = key_lifetime_cap_precheck(
                self._database,
                self._param_types,
                key_hash=key_hash,
                estimate=estimate,
                has_credit_candidate=has_credit_candidate,
                shard_count=key_counter_shards,
                idempotency_scope=scope,
            )
            if cap_verdict == EXHAUSTED:
                from trusted_router.storage_gcp_authorize import AuthorizeVerdict

                # Carry the same spend-window headers as a transactional rejection.
                return (
                    AuthorizeVerdict(AuthorizeOutcome.KEY_LIMIT_EXCEEDED, rate_limit=window_decision),
                    None,
                )
            if cap_verdict == HEADROOM:
                self._lifetime_cap_exhausted_keys.discard(key_hash)

        if fastpath_envelope is not None:
            # The fast path's pilot: the request is held under a lease the
            # front door granted (the envelope), so no credit or key counter
            # hold is taken in Spanner; _authorize_gateway_leased inserts the
            # zero-hold tr_reservation scope row alongside the authorization
            # row, for the settle to price and record. It skips the
            # synchronous headroom check below too: the lease's room, not the
            # unleased balance, admitted it.
            return self._authorize_gateway_leased(
                build_authorization=build_authorization,
                authorization_id=authorization_id,
                workspace_id=workspace_id,
                key_hash=key_hash,
                idempotency_key=idempotency_key,
                idempotency_fingerprint=idempotency_fingerprint,
                reservation_usage_type=str(usage),
                expires_at=expires_at,
                fastpath_envelope=fastpath_envelope,
                fastpath_end_of_life=fastpath_end_of_life,
                fastpath_lease_id=fastpath_lease_id,
                fastpath_mark=fastpath_mark,
                fastpath_reservation_id=fastpath_reservation_id,
                created_at=created_at,
                window_decision=window_decision,
            )

        if has_credit_candidate and workspace_id in self._insufficient_credit_workspaces:
            credit_verdict = credit_exhaustion_precheck(
                self._database,
                self._param_types,
                workspace_id=workspace_id,
                estimate=hold,
                idempotency_scope=scope,
                lease_aware=lease_headroom_503,
                lease_floor=lease_headroom_floor,
            )
            if credit_verdict == EXHAUSTED:
                from trusted_router.storage_gcp_authorize import AuthorizeVerdict

                # With the snapshot the refusal stands on, for the edge's
                # decide shadow (credit_refusal_read.py), and, when leases
                # hold the shortfall of a workspace under the nodes' floor,
                # that snapshot's lease-aware amounts.
                return (
                    AuthorizeVerdict(
                        AuthorizeOutcome.INSUFFICIENT_CREDITS,
                        rate_limit=window_decision,
                        credit_read=getattr(credit_verdict, "credit_read", None),
                        lease_under_floor=getattr(credit_verdict, "lease_under_floor", None),
                    ),
                    None,
                )
            if credit_verdict == LEASE_HELD:
                from trusted_router.storage_gcp_authorize import AuthorizeVerdict

                # The balance is not exhausted, only held in leases: the
                # answer is 503, and the workspace stays remembered, so its
                # next request is answered from this lock-free snapshot
                # again, which re-reads the rows and the leases each time.
                return (
                    AuthorizeVerdict(AuthorizeOutcome.LEASE_HEADROOM, rate_limit=window_decision),
                    None,
                )
            if credit_verdict == HEADROOM:
                self._insufficient_credit_workspaces.discard(workspace_id)

        credit_shard_candidates = (
            self._credit_shard_candidates(workspace_id) if has_credit_candidate else (UNSHARDED,)
        )

        def run_authorize(candidates: tuple[int, ...]) -> dict[str, Any]:
            def invoke() -> dict[str, Any]:
                # The workspace's turn for its credit row. A BYOK-only
                # reserve writes no credit row. A strict-budget authorize
                # already takes turns on its key's own slot and holds it
                # here; it is not made to wait a second time.
                with self._credit_row_gate(
                    workspace_id, "authorize",
                    writes_credit_row=has_credit_candidate and not strict_budget,
                ):
                    return authorize_atomic(
                        self._database,
                        self._param_types,
                        workspace_id=workspace_id,
                        key_hash=key_hash,
                        estimate=estimate,
                        reservation=reservation,
                        trust_settings=self.trust_settings,
                        has_credit_candidate=has_credit_candidate,
                        reservation_usage_type=str(usage),
                        idempotency_scope=scope,
                        idempotency_fingerprint=idempotency_fingerprint,
                        expires_at=expires_at,
                        created_at=created_at,
                        build_authorization=build_authorization,
                        build_auth_body=build_body,
                        request_record_write_mode=self.request_record_write_mode,
                        # Retain `candidates` in full outside this transaction for the
                        # lock-free aggregate check and cold rebalance below. A depleted
                        # workspace must never make one rejected transaction lock every
                        # configured shard.
                        credit_shard_candidates=bounded_credit_shard_candidates(candidates),
                        key_shard_candidates=key_shard_candidates,
                        skip_key_limit=skip_key_limit,
                        speculate_key_limit=speculate_key_limit,
                        strict_budget=strict_budget,
                        enforce_strict_windows=not strict_budget_alert_only,
                        authorization_id=authorization_id,
                    )

            try:
                return invoke()
            except _AuthorizationReplay as replay:
                # authorize_atomic builds its response object before opening
                # the transaction. Drop that stale object and enter once more:
                # the scoped read or a unique-index collision returns the
                # winner without committing any new key or credit hold.
                built_authorizations.pop(replay.authorization_id, None)
                return invoke()

        # The key repair below must retry on the credit shards that last held
        # funds. After a "retry that exact funded shard" credit fix, the original
        # bounded prefix would miss the funds again and turn an affordable
        # request into a retryable 503.
        last_credit_candidates = credit_shard_candidates

        # The read of the credit rows a final insufficient_credits names
        # (credit_refusal_read.py): the last one made after the last
        # authorize transaction, so a read from before a retried transaction
        # never speaks for that transaction's refusal. None when the last
        # refusal was followed by none, and then the 402 names no read. The
        # lease read after a final refusal (_lease_verdict_after_refusal) is
        # not one it names.
        credit_read: CreditRefusalRead | None = None

        def note_credit_read(read: CreditRefusalRead | None) -> None:
            nonlocal credit_read
            credit_read = read

        def run_tracked(candidates: tuple[int, ...]) -> dict[str, Any]:
            nonlocal last_credit_candidates
            last_credit_candidates = candidates
            note_credit_read(None)
            return run_authorize(candidates)

        aggregate_exhaustion_proven = False
        proactive_reload_done = False
        forced_reload_done = False
        cooldown_passed = False
        debt_mark_checked = False
        # Request-wide, like the heal itself: a heal that raised may have left
        # a stale debt mark, which refuses every shard while the precheck
        # (which does not read the mark) still sees them funded. A refusal
        # after it cannot be called the race.
        debt_mark_heal_failed = False
        # Whether the last entry's bounded loop below ran out of attempts,
        # each ended by its repair: the designed race the multi-shard 503
        # further down is marked for.
        credit_headroom_raced = False

        def recover_credit(
            result: dict[str, Any], *, after_key_repair: bool = False,
        ) -> dict[str, Any]:
            nonlocal credit_shard_candidates, aggregate_exhaustion_proven
            nonlocal proactive_reload_done, forced_reload_done, cooldown_passed
            nonlocal debt_mark_checked, debt_mark_heal_failed, credit_headroom_raced
            # Per entry: after a key repair the second entry's loop alone
            # decides how the final refusal is answered.
            credit_headroom_raced = False
            # run_tracked shares last_credit_candidates across both entries too.
            if result["outcome"] != AuthorizeOutcome.INSUFFICIENT_CREDITS or not has_credit_candidate:
                return result
            if not debt_mark_checked:
                # A stale debt mark (section 4.7) refuses a funded workspace on
                # every shard, one shard or many. Heal it once per request,
                # before anything below reads the shards.
                debt_mark_checked = True
                try:
                    # Its snapshot, every row, is the read a one-row
                    # workspace's 402 names: that refusal's conditional
                    # UPDATE decided at its own instant and read nothing,
                    # and this snapshot, after it, corroborates it.
                    healed = self._heal_stale_debt_mark(
                        workspace_id,
                        on_read=lambda headroom, read_timestamp_ns: note_credit_read(
                            CreditRefusalRead.of(HEAL_READ, hold, headroom, read_timestamp_ns)
                        ),
                    )
                except Exception:
                    log.warning(
                        "credit debt-mark heal failed; keeping the refusal workspace=%s",
                        workspace_id,
                        exc_info=True,
                    )
                    debt_mark_heal_failed = True
                    healed = False
                if healed:
                    result = run_tracked(credit_shard_candidates)
                    if result["outcome"] != AuthorizeOutcome.INSUFFICIENT_CREDITS:
                        return result
            from trusted_router import storage_gcp_credit_rebalance as rebalance_mod

            # A bounded write-set rejection is cold. Refresh once so a remote
            # pause/drain split or unshard cannot produce a false 402 until the
            # normal TTL expires. Requests accepted inside the bounded prefix
            # never pay this read; a later funded shard needs one snapshot.
            previous_count = len(credit_shard_candidates)
            try:
                if after_key_repair and not proactive_reload_done:
                    # A remote split during key repair can hide behind this
                    # request's first refresh. Proactive freshness and an
                    # INCOMPLETE precheck each get one independent reload:
                    # at most TWO dedupe-bypassing reads per request, both cold.
                    proactive_reload_done = True
                    self._credit_shard_counts.invalidate(workspace_id)
                    refreshed_candidates = self._credit_shard_candidates(workspace_id)
                else:
                    refreshed_candidates = self._refresh_credit_shard_candidates(workspace_id)
            except Exception:
                log.warning(
                    "credit shard-count refresh failed on reject path; "
                    "keeping cached count workspace=%s",
                    workspace_id,
                    exc_info=True,
                )
                refreshed_candidates = credit_shard_candidates
            if len(refreshed_candidates) != previous_count:
                credit_shard_candidates = refreshed_candidates
                result = run_tracked(credit_shard_candidates)

            def rebalance(candidates: tuple[int, ...]) -> dict[str, int | str]:
                rebalanced = rebalance_mod.rebalance_credit_for_estimate(
                    self._database,
                    self._param_types,
                    workspace_id=workspace_id,
                    shard_count=len(candidates),
                    target_shard=candidates[0],
                    # The credit shards are consolidated for the credit hold.
                    estimate=hold,
                )
                if rebalanced.get("outcome") == rebalance_mod.RebalanceOutcome.INSUFFICIENT and "rows" in rebalanced:
                    # Its locked read proves the balance exhausted: the
                    # read the refusal stands on, with no read timestamp.
                    note_credit_read(CreditRefusalRead(
                        REBALANCE_READ, hold, int(rebalanced["rows"]), int(rebalanced["available_micro"]),
                        int(rebalanced["most_micro"]),
                    ))
                return rebalanced

            # A concurrent request can consume the newly consolidated target
            # between rebalance commit and our retry. Retry this cold path a
            # small bounded number of times; true aggregate exhaustion exits
            # from the snapshot precheck before entering the RW repair.
            for _attempt in range(3):
                if (
                    result["outcome"] != AuthorizeOutcome.INSUFFICIENT_CREDITS
                    or len(credit_shard_candidates) <= 1
                ):
                    break
                precheck = rebalance_mod.credit_headroom_precheck(
                    self._database,
                    self._param_types,
                    workspace_id=workspace_id,
                    shard_count=len(credit_shard_candidates),
                    shard_candidates=credit_shard_candidates,
                    # Aggregate credit headroom is judged for the credit hold.
                    estimate=hold,
                )
                verdict = precheck.outcome
                if verdict == rebalance_mod.RebalanceOutcome.INSUFFICIENT:
                    # Its snapshot proves the balance exhausted: the read
                    # the refusal stands on.
                    note_credit_read(getattr(precheck, "credit_read", None))
                    aggregate_exhaustion_proven = True
                    break
                if verdict == rebalance_mod.RebalanceOutcome.NOT_NEEDED:
                    if precheck.candidate_shard is None:  # pragma: no cover - invariant
                        raise RuntimeError("credit headroom precheck omitted its candidate")
                    # The bounded random prefix missed funded later shards.
                    # Retry those rows (bounded like any authorize) instead of
                    # either returning a false 402 or expanding into an
                    # all-shard write transaction. One row alone lost to a
                    # peer's hold three times in a row on 2026-11-04.
                    result = run_tracked(
                        precheck.funded_shards or (precheck.candidate_shard,)
                    )
                    continue
                if verdict == rebalance_mod.RebalanceOutcome.INCOMPLETE and not forced_reload_done:
                    # The observed shard set doesn't match the count we hold —
                    # most likely a remote unshard/split behind the refresh's
                    # dedupe window, not corruption. Force ONE dedupe-bypassing
                    # reload before treating it as fail-closed: a real count
                    # change re-runs authorize on the true shard set (a clean
                    # 402/accept), while an unchanged count falls through to
                    # the authoritative RW rebalance on the next iteration.
                    forced_reload_done = True
                    try:
                        self._credit_shard_counts.invalidate(workspace_id)
                        reloaded_candidates = self._credit_shard_candidates(workspace_id)
                    except Exception:
                        log.warning(
                            "credit shard-count forced reload failed after "
                            "incomplete precheck workspace=%s",
                            workspace_id,
                            exc_info=True,
                        )
                        break
                    if len(reloaded_candidates) != len(credit_shard_candidates):
                        credit_shard_candidates = reloaded_candidates
                        result = run_tracked(credit_shard_candidates)
                    continue
                # The cooldown gates only a request's FIRST repair. Later loop
                # iterations of the same request are the steal-race retries this
                # loop exists for (a concurrent request drained our consolidated
                # target between rebalance commit and re-authorize) and must not
                # be blocked by our own just-recorded timestamp.
                if not cooldown_passed:
                    if not self._credit_rebalance_cooldown_allows(workspace_id):
                        # A peer may still be consolidating funds. Recheck
                        # after a short wait outside any transaction rather
                        # than exposing that sub-second race as an immediate
                        # 503. The existing three-attempt cap bounds this to
                        # two waits per recovery entry (four / 1s per request),
                        # and the cooldown still gates writes.
                        if _attempt < 2:
                            time.sleep(0.25)
                            continue
                        # Aggregate funds exist but are genuinely fragmented.
                        # The cooldown protects Spanner from a rebalance
                        # stampede; reporting 402 here would be an accounting
                        # lie, so ask the caller to retry instead. Its own
                        # type, a StoreUnavailable to every handler: the route
                        # marks this 503 so the authorize-503 alert and the
                        # deploy gate can tell it from a storage outage.
                        log.warning(
                            "credit rebalance cooldown exhausted workspace=%s attempts=%d",
                            workspace_id, _attempt + 1,
                        )
                        raise CreditRebalanceBusy("credit escrow rebalance is busy; retry")
                    cooldown_passed = True
                rebalance_result = rebalance(credit_shard_candidates)
                log.info(
                    "credit rebalance workspace=%s outcome=%s moved_micro=%s "
                    "mode=%s estimate=%s attempt=%d",
                    workspace_id,
                    rebalance_result["outcome"],
                    rebalance_result.get("moved_micro", 0),
                    rebalance_result.get("mode", "none"),
                    estimate,
                    _attempt + 1,
                )
                if rebalance_result["outcome"] == rebalance_mod.RebalanceOutcome.INCOMPLETE:
                    raise RuntimeError(
                        "configured credit shard set is incomplete after cache refresh"
                    )
                if rebalance_result["outcome"] in {
                    rebalance_mod.RebalanceOutcome.MOVED,
                    rebalance_mod.RebalanceOutcome.NOT_NEEDED,
                }:
                    result = run_tracked(credit_shard_candidates)
                    continue
                if rebalance_result["outcome"] == rebalance_mod.RebalanceOutcome.INSUFFICIENT:
                    # This verdict comes from a locked read of every configured
                    # shard and is at least as authoritative as the snapshot
                    # precheck. Preserve the honest 402 instead of turning a
                    # concurrent final-credit race into a spurious 503.
                    aggregate_exhaustion_proven = True
                break
            else:
                # Every attempt ended in `continue` after its repair (a retry
                # on the funded shards, a rebalance and re-authorize, a forced
                # reload, a cooldown wait) and the workspace's own concurrent
                # requests took the headroom each time. A loop that broke out
                # early (proven exhaustion, a failed forced reload, a
                # rebalance outcome not handled above) is not this race.
                credit_headroom_raced = True
            return result

        # The strict budget's deadline, kept for the lease read after a
        # refusal below, which must not outlast the budget the transaction
        # ran under.
        strict_deadline: float | None = None
        if strict_budget:
            from trusted_router.storage_gcp_io import spanner_rpc_budget
            from trusted_router.strict_budget import STRICT_BUDGET_SECONDS, strict_budget_slot

            strict_deadline = time.monotonic() + STRICT_BUDGET_SECONDS

            @spanner_rpc_budget(STRICT_BUDGET_SECONDS)
            def strict_authorize() -> dict[str, Any]:
                with strict_budget_slot(key_hash):
                    return recover_credit(run_tracked(credit_shard_candidates))

            result = strict_authorize()
        else:
            result = recover_credit(run_tracked(credit_shard_candidates))

        # Match authorize's credit-before-key precedence when both escrows fragment.
        if result["outcome"] == AuthorizeOutcome.KEY_LIMIT_EXCEEDED and key_counter_shards > 1:
            from trusted_router.storage_gcp_key_escrow import (
                rebalance_key_limit_headroom,
            )

            if rebalance_key_limit_headroom(
                self._database,
                self._param_types,
                key_hash=key_hash,
                shard_count=key_counter_shards,
                estimate=estimate,
                preferred_shard=key_shard_candidates[0],
            ):
                result = run_tracked(last_credit_candidates)
                result = recover_credit(result, after_key_repair=True)
        if (
            result["outcome"] == AuthorizeOutcome.INSUFFICIENT_CREDITS
            and len(credit_shard_candidates) > 1
            and not aggregate_exhaustion_proven
        ):
            # A bounded retry race or incomplete precheck is not proof that
            # the customer's aggregate balance is exhausted. Preserve the
            # accounting contract by returning retryable unavailability;
            # only proven aggregate exhaustion above may return a 402.
            if credit_headroom_raced and not debt_mark_heal_failed:
                # The race the loop is bounded for, lost on every attempt.
                # Its own type, a StoreUnavailable to every handler: the
                # route marks this 503 so the authorize-503 alert and the
                # deploy gate can tell it from a storage outage. Not after a
                # failed heal: a stale mark, not the race, may have refused.
                raise CreditHeadroomRaced("credit headroom changed concurrently; retry")
            raise StoreUnavailable("credit headroom changed concurrently; retry")
        outcome = result["outcome"]
        if outcome == AuthorizeOutcome.KEY_LIMIT_EXCEEDED and not skip_key_limit:
            self._lifetime_cap_exhausted_keys.add(key_hash)
        # The lease-aware amounts of a 402 that leases would have made the
        # 503 were the workspace not under the nodes' floor; None otherwise.
        lease_under_floor: LeaseUnderFloor | None = None
        if outcome == AuthorizeOutcome.INSUFFICIENT_CREDITS and has_credit_candidate:
            # Final here: a multi-shard miss without proven aggregate exhaustion
            # raised StoreUnavailable above instead of returning a 402.
            # Remembered either way: a later request is answered from the
            # precheck's lock-free snapshot, which tells an exhausted balance
            # (402) from one held in leases (503) on every hit.
            self._insufficient_credit_workspaces.add(workspace_id)
            if lease_headroom_503:
                # One snapshot, on the refusal path alone: the rows still
                # cannot cover the hold and live leases hold the rest, for a
                # workspace at or above the nodes' floor. Any other verdict keeps
                # today's 402, as does a read that failed with time left.
                lease_verdict = self._lease_verdict_after_refusal(
                    workspace_id, hold, strict_deadline, lease_headroom_floor,
                )
                if lease_verdict == LEASE_HELD:
                    from trusted_router.storage_gcp_authorize import AuthorizeVerdict

                    return (
                        AuthorizeVerdict(
                            AuthorizeOutcome.LEASE_HEADROOM,
                            rate_limit=getattr(outcome, "rate_limit", None) or window_decision,
                        ),
                        None,
                    )
                lease_under_floor = getattr(lease_verdict, "lease_under_floor", None)
        authorization: GatewayAuthorization | None = None
        if outcome == AuthorizeOutcome.ACCEPTED:
            # authorize_atomic stamps one client timestamp onto both the object
            # and the inserted typed row/payload. No commit-generated response
            # field exists, so the just-inserted object is byte-for-byte the
            # response record and a strong post-commit point read adds no truth.
            authorization = built_authorizations[result["authorization_id"]]
        elif outcome == AuthorizeOutcome.REPLAY:
            # A replay must respond from the winner's stored authorization, not
            # this call's provisional object, and its typed column, payload, and
            # scope reservation must all agree.
            scope_reservation_id = (
                str(result["reservation_id"])
                if result.get("reservation_id") is not None
                else None
            )
            authorization = self._read_checked_replay_authorization(
                workspace_id=workspace_id,
                authorization_id=str(result["authorization_id"]),
                scope_reservation_id=scope_reservation_id,
                commit_could_be_sent=False,
            )
        from trusted_router.storage_gcp_authorize import AuthorizeVerdict

        verdict = AuthorizeVerdict(
            outcome,
            rate_limit=getattr(outcome, "rate_limit", None) or window_decision,
            credit_read=credit_read if outcome == AuthorizeOutcome.INSUFFICIENT_CREDITS else None,
            lease_under_floor=(
                lease_under_floor if outcome == AuthorizeOutcome.INSUFFICIENT_CREDITS else None
            ),
        )
        return verdict, authorization

    def _lease_verdict_after_refusal(
        self, workspace_id: str, hold: int, strict_deadline: float | None, lease_floor: int = 0,
    ) -> str:
        """The lease-aware precheck's verdict on a refused hold
        (fastpath_lease_headroom_503): LEASE_HELD when its shortfall sits in
        the fast path's leases of a workspace at or above `lease_floor`;
        EXHAUSTED with the amounts read when only the floor keeps it from
        that. One snapshot, under a strict key's budget when the transaction
        ran under one (its deadline, not a fresh one). DEFER on any failure.
        Every verdict but LEASE_HELD keeps today's 402, except a DEFER with the
        request's whole time over: nobody looked, so nothing says that the
        credit is spent, and the gateway, which remembers a 402 for the key, is
        told to try again (StoreUnavailable)."""
        from contextlib import nullcontext

        from trusted_router.storage_gcp_authorize import DEFER, credit_exhaustion_precheck
        from trusted_router.storage_gcp_io import spanner_rpc_deadline

        try:
            with spanner_rpc_deadline(strict_deadline) if strict_deadline is not None else nullcontext():
                verdict = credit_exhaustion_precheck(
                    self._database,
                    self._param_types,
                    workspace_id=workspace_id,
                    estimate=hold,
                    lease_aware=True,
                    lease_floor=lease_floor,
                )
        except Exception:
            log.warning(
                "lease headroom read failed after a refusal; the refusal stands while the request has time workspace=%s",
                workspace_id,
                exc_info=True,
            )
            verdict = DEFER
        if verdict == DEFER and shared_rpc_budget_remaining() == 0:
            raise StoreUnavailable("no time left to tell spent credit from credit in leases; retry")
        return verdict

    def reap_expired_reservations(self, *, now: Any, limit: int = 100) -> int:
        from trusted_router.storage_gcp_authorize import (
            reap_expired_reservations as _reap,
        )

        return _reap(self._database, self._param_types, now=now, limit=limit,
                     async_fence=bool(getattr(self.trust_settings, "async_settle_protection", False)))

    def reap_expired_reservations_result(
        self,
        *,
        now: Any,
        limit: int = 100,
        snapshot_booking_enabled: bool = False,
    ) -> Any:
        from trusted_router.storage_gcp_authorize import (
            reap_expired_reservations_result as _reap_result,
        )

        return _reap_result(
            self._database,
            self._param_types,
            now=now,
            limit=limit,
            snapshot_booking_enabled=snapshot_booking_enabled,
            async_fence=bool(getattr(self.trust_settings, "async_settle_protection", False)),
            operational_analytics_outbox=getattr(
                self,
                "_operational_analytics_outbox",
                None,
            ),
        )

    def expired_leased_authorizations(
        self,
        *,
        now: Any,
        limit: int,
    ) -> list[tuple[str, int]]:
        from trusted_router.storage_gcp_authorize import (
            expired_leased_authorizations as _expired_leased,
        )

        return _expired_leased(self._database, self._param_types, now=now, limit=limit)

    def typed_key_usage(
        self,
        key_hash: str,
        *,
        allow_stale: bool = False,
    ) -> dict[str, Any] | None:
        """One point-read of the typed tr_key_limit row: live lifetime counters
        (post-flip the JSON api_key copies are frozen/stale) + the lazy window
        usage (stale windows read as zero). None when the row is missing —
        callers fall back to the JSON values."""
        from trusted_router.spend_windows import utcnow, window_floors

        pt = self._param_types
        # Display callers opt into five-second staleness. The default remains
        # strong because the same method decides whether to emit a one-shot
        # budget alert; a stale below-threshold read could suppress that email.
        snapshot_options: dict[str, Any] = {"multi_use": True}
        if allow_stale:
            snapshot_options["exact_staleness"] = dt.timedelta(seconds=5)
        with self._database.snapshot(**snapshot_options) as snapshot:
            key = self._read_entity_from(snapshot, "api_key", key_hash, ApiKey)
            if key is None:
                return None
            shard_count = key_usage_shard_count(key)
            rows = list(
                snapshot.execute_sql(
                    "SELECT shard, usage, byok_usage, reserved, day_usage, day_start, "
                    "week_usage, week_start, month_usage, month_start "
                    "FROM tr_key_limit WHERE key_hash=@pk AND shard>=0 "
                    "AND shard<@shard_count ORDER BY shard",
                    params={"pk": key_hash, "shard_count": shard_count},
                    param_types={"pk": pt.STRING, "shard_count": pt.INT64},
                )
            )
        if not rows:
            return None
        if [int(row[0]) for row in rows] != list(range(shard_count)):
            raise RuntimeError("configured tr_key_limit usage shard set is incomplete")
        floors = window_floors(utcnow())
        usage = sum(int(row[1]) for row in rows)
        byok = sum(int(row[2]) for row in rows)
        reserved = sum(int(row[3]) for row in rows)

        def current_window_usage(usage_index: int, start_index: int, window: str) -> int:
            return sum(
                int(row[usage_index] or 0)
                for row in rows
                if row[start_index] is not None and row[start_index] >= floors[window]
            )

        return {
            "usage": usage,
            "byok_usage": byok,
            "reserved": reserved,
            "windows": {
                "daily": current_window_usage(4, 5, "daily"),
                "weekly": current_window_usage(6, 7, "weekly"),
                "monthly": current_window_usage(8, 9, "monthly"),
            },
            "window_starts": floors,
        }

    def typed_credit_snapshot(self, workspace_id: str) -> tuple[int, int, int] | None:
        """Sum the workspace's active authoritative credit sub-ledgers.

        Returns (total_credits, total_usage, reserved) microdollars. A workspace
        without a metadata account returns None. Any missing active typed shard
        is ledger corruption and fails closed; JSON money is never consulted.
        """
        # This exact snapshot also feeds auto-refill decisions. Do not reuse the
        # allow-stale authorize cache here: after a split, a stale smaller count
        # could understate available credit and charge a card prematurely.
        with self._database.snapshot(multi_use=True) as snapshot:
            account = self._read_entity_from(snapshot, "credit", workspace_id, CreditAccount)
            if account is None:
                return None
            return self._refill_balance_from(snapshot, workspace_id, account)

    def typed_refill_balance(self, workspace_id: str) -> tuple[int, int] | None:
        """An auto-refill's two balances, read in one snapshot.

        The first is credits less usage less what is reserved, as
        typed_credit_snapshot's counters give it. The second is what the
        workspace's open and draining fast-path leases still hold of what is
        reserved: a lease reserves headroom it has not spent
        (fastpath/internal/store/grant.go). The balance the threshold is
        compared with is their sum, so a busy workspace's card is not
        charged while most of its balance sits unspent in a lease;
        claim_auto_refill decides on the same sum in its transaction. A
        charge a lease's owner has decided and its auditor has not booked
        still counts in the sum as unspent, and may pass what the lease
        holds (the owner stores that shortfall later), so a check waits for
        its booking first: services/refill_followups.booking_evidence reads
        the front door's disposition, which answers settled once the
        auditor's commit that books the charge has landed. One snapshot, so
        a booking, grant or return between the reads is neither counted
        twice nor missed. A workspace without a metadata account returns
        None.
        """
        with self._database.snapshot(multi_use=True) as snapshot:
            account = self._read_entity_from(snapshot, "credit", workspace_id, CreditAccount)
            if account is None:
                return None
            held = self._lease_held_from(snapshot, workspace_id)
            credits, usage, reserved = self._refill_balance_from(snapshot, workspace_id, account)
            return credits - usage - reserved, held

    def _lease_held_from(self, reader: Any, workspace_id: str) -> int:
        # The statement credit_exhaustion_precheck reads for the same term:
        # each live lease's donors' remaining allocation, two index seeks
        # bounded to the workspace's live leases, then their donors by key.
        rows = list(
            reader.execute_sql(
                "/* fastpath_lease_held_of */ "
                "SELECT COALESCE(SUM(d.allocation - d.consumed), 0) "
                "FROM tr_lease@{FORCE_INDEX=tr_lease_by_state} AS l "
                "JOIN tr_lease_donor AS d "
                "ON d.workspace_id = l.workspace_id AND d.lease_id = l.lease_id "
                "WHERE l.state IN ('open', 'draining') AND l.workspace_id=@ws",
                params={"ws": workspace_id},
                param_types={"ws": self._param_types.STRING},
            )
        )
        # An aggregate with COALESCE: always one row, never NULL.
        return max(0, int(rows[0][0]))

    def _refill_balance_from(
        self, reader: Any, workspace_id: str, account: CreditAccount,
    ) -> tuple[int, int, int]:
        pt = self._param_types
        shard_count = credit_shard_count(account)
        rows = list(
            reader.execute_sql(
                "SELECT shard, total_credits, total_usage, reserved FROM tr_credit_balance "
                "WHERE workspace_id=@pk AND shard>=0 AND shard<@shard_count ORDER BY shard",
                params={"pk": workspace_id, "shard_count": shard_count},
                param_types={"pk": pt.STRING, "shard_count": pt.INT64},
            )
        )
        if not rows:
            raise RuntimeError(
                f"missing authoritative tr_credit_balance rows for workspace {workspace_id}"
            )
        observed_shards = [int(row[0]) for row in rows]
        if observed_shards != list(range(shard_count)):
            raise RuntimeError(
                "configured tr_credit_balance shard set is incomplete for "
                f"workspace {workspace_id}: expected {list(range(shard_count))}, "
                f"observed {observed_shards}"
            )
        return (
            sum(int(row[1]) for row in rows),
            sum(int(row[2]) for row in rows),
            sum(int(row[3]) for row in rows),
        )

    def typed_credit_trust_snapshot(
        self, workspace_id: str
    ) -> tuple[int, dt.datetime | None] | None:
        account = self.get_credit_account(workspace_id)
        if account is None:
            return None
        expected = credit_shard_count(account)
        with self._database.snapshot() as snapshot:
            rows = list(
                snapshot.execute_sql(
                    "SELECT shard, trust_tier, trust_latched_at FROM tr_credit_balance "
                    "WHERE workspace_id=@pk ORDER BY shard",
                    params={"pk": workspace_id},
                    param_types={"pk": self._param_types.STRING},
                )
            )
        if [int(row[0]) for row in rows] != list(range(expected)):
            return None
        values = {(int(row[1] or 0), row[2]) for row in rows}
        if len(values) != 1:
            return None
        tier, latch = values.pop()
        from trusted_router.trust_tiers import effective_trust_tier
        return effective_trust_tier(tier, trust_latched_at=latch), latch

    def list_trust_tier_workspace_ids(self) -> tuple[str, ...]:
        with self._database.snapshot() as snapshot:
            rows = snapshot.execute_sql(
                "SELECT DISTINCT workspace_id FROM tr_credit_balance ORDER BY workspace_id"
            )
            return tuple(str(row[0]) for row in rows)

    def recompute_workspace_trust_tier(
        self,
        workspace_id: str,
        *,
        qualifying_providers: frozenset[str],
        tier3_min_days: int,
        tier3_min_paid_microdollars: int,
        now: dt.datetime,
        observe: Callable[[str, str], None] | None = None,
    ) -> int:
        return recompute_workspace_trust_tier_tx(
            run_in_transaction=self._run_in_transaction,
            param_types=self._param_types,
            read_entity_tx=self._read_entity_tx,
            workspace_id=workspace_id,
            qualifying_providers=qualifying_providers,
            tier3_min_days=tier3_min_days,
            tier3_min_paid_microdollars=tier3_min_paid_microdollars,
            now=now,
            snapshot=lambda: self._database.snapshot(multi_use=True),
            observe=observe,
        )

    def read_typed_reservation(self, reservation_id: str) -> dict[str, Any] | None:
        """Point-read a typed reservation for outbox lost-claim disambiguation.

        The drain needs `actual_micro` to distinguish charged replays from
        free releases after claim_reservation reports an already-settled row.
        """
        from trusted_router.storage_gcp_counter_dml import read_reservation

        # Lost-claim recovery decides whether money was already booked; keep its
        # reservation read strong.
        with self._database.snapshot() as snapshot:
            return read_reservation(snapshot, self._param_types, reservation_id)

    def is_typed_reservation(self, reservation_id: str | None, authorization_id: str) -> bool:
        """Settle/refund origin detection (codex 3e): typed iff a tr_reservation
        row exists for this reservation id AND its authorization_id matches — so a
        request that reserved typed settles typed, and a JSON one settles JSON,
        regardless of the current cohort flag.

        Returns false when there is no reservation id."""
        if not reservation_id:
            return False
        from trusted_router.storage_gcp_counter_dml import read_reservation

        # This selects the settle/refund implementation, so an old answer could
        # route money through the wrong ledger. Keep it strong.
        with self._database.snapshot() as snapshot:
            res = read_reservation(snapshot, self._param_types, reservation_id)
        return res is not None and res.get("authorization_id") == authorization_id

    def get_typed_authorization_by_idempotency(
        self, workspace_id: str, key_hash: str, idempotency_key: str
    ) -> GatewayAuthorization | None:
        """Find a typed authorization by its scoped idempotency key so a retry
        replays the typed authorization instead of creating a second hold
        (codex 3e route review #2)."""
        from trusted_router.storage_gcp_counter_dml import read_reservation_by_idempotency
        from trusted_router.storage_gcp_keys import (
            _gateway_authorization_idempotency_index_id,
        )

        scope = _gateway_authorization_idempotency_index_id(workspace_id, key_hash, idempotency_key)
        # This is the authorize replay/double-hold guard, not display state.
        with self._database.snapshot() as snapshot:
            existing = read_reservation_by_idempotency(snapshot, self._param_types, scope)
        if existing is None:
            return None
        scope_reservation_id = (
            str(existing["reservation_id"])
            if existing["reservation_id"] is not None
            else None
        )
        return self._read_checked_replay_authorization(
            workspace_id=workspace_id,
            authorization_id=str(existing["authorization_id"]),
            scope_reservation_id=scope_reservation_id,
            commit_could_be_sent=False,
        )

    def reserve_key_limit(
        self,
        key_hash: str,
        amount_microdollars: int,
        *,
        usage_type: str,
    ) -> KeyLimitReserveResult:
        return self.api_keys.reserve_limit(key_hash, amount_microdollars, usage_type=usage_type)

    def settle_key_limit(
        self,
        key_hash: str,
        reserved_microdollars: int,
        actual_microdollars: int,
        *,
        usage_type: str,
    ) -> None:
        self.api_keys.settle_limit(
            key_hash, reserved_microdollars, actual_microdollars, usage_type=usage_type
        )

    def refund_key_limit(
        self,
        key_hash: str,
        reserved_microdollars: int,
        *,
        usage_type: str,
    ) -> None:
        self.api_keys.refund_limit(key_hash, reserved_microdollars, usage_type=usage_type)

    # Generations + activity + benchmarks delegate to storage_gcp_generations.
    def add_generation(self, generation: Generation) -> None:
        self.generation_store.add(generation)

    def record_prepaid_generation(self, generation: Generation) -> bool:
        return self.generation_store.record_prepaid(generation)

    def record_client_events_batch(self, payload: dict[str, Any]) -> None:
        outbox = self._operational_analytics_outbox
        if outbox is None:
            log.warning(
                "spanner.client_events_outbox_disabled_drop",
                extra={
                    "tenant": str(payload["tenant_id"])[:12],
                    "batch_id": payload["batch_id"],
                },
            )
            return
        try:
            outbox.enqueue_client_events(payload)
        except Exception as exc:
            if is_duplicate_key_error(exc):
                log.info(
                    "spanner.client_events_duplicate",
                    extra={
                        "tenant": str(payload["tenant_id"])[:12],
                        "batch_id": payload["batch_id"],
                    },
                )
                return
            log.exception(
                "spanner.client_events_enqueue_failed",
                extra={
                    "tenant": str(payload["tenant_id"])[:12],
                    "batch_id": payload["batch_id"],
                    "error_class": type(exc).__name__,
                },
            )
            raise

    def get_generation(self, generation_id: str) -> Generation | None:
        return self.generation_store.get(generation_id)

    def record_provider_benchmark(self, sample: ProviderBenchmarkSample) -> None:
        self.generation_store.record_benchmark(sample)

    def provider_benchmark_samples(
        self,
        *,
        date: str | None = None,
        provider: str | None = None,
        model: str | None = None,
        limit: int = 1000,
    ) -> list[ProviderBenchmarkSample]:
        return self._require_operational_analytics().benchmark_samples(
            date=date,
            provider=provider,
            model=model,
            limit=limit,
        )

    def provider_balanced_benchmark_samples(
        self,
        *,
        cutoff: str | None,
        per_provider_limit: int,
        limit: int,
    ) -> list[ProviderBenchmarkSample]:
        return self._require_operational_analytics().balanced_benchmark_samples(
            cutoff=cutoff,
            per_provider_limit=per_provider_limit,
            limit=limit,
        )

    def provider_route_benchmark_samples(
        self,
        *,
        cutoff: str,
        per_route_limit: int,
        limit: int,
    ) -> list[ProviderBenchmarkSample]:
        # This is one derived monitoring sweep, not a customer read. Exact
        # parity is owned by the background verifier; synchronously shadowing
        # every route in a second store recreated the N x 2 fanout this method
        # exists to remove.
        return self._require_operational_analytics().route_benchmark_samples(
            cutoff=cutoff,
            per_route_limit=per_route_limit,
            limit=limit,
        )

    def provider_account_refusal_samples(
        self,
        *,
        cutoff: str,
        per_route_limit: int,
        limit: int,
    ) -> list[ProviderBenchmarkSample]:
        return self._require_operational_analytics().account_refusal_samples(
            cutoff=cutoff, per_route_limit=per_route_limit, limit=limit,
        )

    def public_analytics_snapshot(self, name: str) -> dict[str, Any] | None:
        return self._require_operational_analytics().public_snapshot(name)

    def operational_analytics_outbox_freshness(self) -> OutboxFreshness:
        """The age of the oldest row the drain has not delivered yet.

        Failures are reported as `unreachable`, never as an empty outbox: the
        two are one value apart in the naive shape (`None`) and opposite in
        meaning, and this is the number an external check uses to decide the
        pipeline is alive.

        The durable-outbox answer comes from the VM poller's HEARTBEAT, not
        from the outbox. The per-shard head read
        (`SpannerOperationalAnalyticsOutbox.oldest_enqueued_at`) steps over
        seven days of deleted-row versions and cost 823-957 ms of Spanner CPU
        per execution in production (2026-09-05), once per Cloud Run instance
        per minute; a test pins that no production request path calls it any
        more. The poller already knows the outbox head, floored by its own
        committed deletes, and publishes it after each pass
        (`clickhouse.ingest_operational_outbox.OutboxHeartbeatPublisher`) into
        `tr_operational_outbox_heartbeat` and, during the transition, the
        legacy `tr_entities` row. This is one statement of two primary-key
        point reads; see `_read_outbox_heartbeat_row`.

        Fail-closed: a heartbeat that is absent, unreadable, or older than
        `OUTBOX_HEARTBEAT_MAX_AGE_SECONDS` publishes `poller_stale`, and
        nothing here falls back to scanning the outbox. A lag this process has
        not observed is not a lag of 0. Age is the row's Spanner commit time
        (`updated_at`), so a poller with a skewed wall clock can neither look
        fresher nor staler than its last committed write; its `observed_at`
        stays in the body for lag arithmetic and diagnostics.

        Rollout order is a runtime dependency: the VM poller
        (`scripts/deploy/clickhouse_live_ingestion.sh`) must be deployed
        FIRST and have written a row -- `SELECT body FROM
        tr_operational_outbox_heartbeat WHERE id='spanner-poller'` (or the
        legacy `tr_entities` row) returns one -- before the control
        plane that runs this code. Reversed, this reads `poller_stale` until
        the first heartbeat lands and the fleet freshness checker fails, by
        design. See docs/clickhouse-reliability.md.

        Bounded like `readiness_check` above, and for the sharper reason that
        this read is on the PUBLIC /status.json path inside an async handler --
        a blocking wait there stops the event loop, not one thread. A timeout
        raises and degrades to `unreachable` here, and never propagates.
        """
        outbox = self._operational_analytics_outbox
        if outbox is None:
            return OutboxFreshness.unavailable(BACKEND_SPANNER, REASON_NOT_CONFIGURED)
        from trusted_router.operational_analytics_direct import (
            DirectOperationalAnalyticsSink,
        )

        if isinstance(outbox, DirectOperationalAnalyticsSink):
            oldest, stats = outbox.freshness_snapshot()
            seconds_since_last_delivery = (
                None
                if stats.last_success_unix <= 0
                else max(0.0, time.time() - stats.last_success_unix)
            )
            return OutboxFreshness(
                backend=BACKEND_DIRECT,
                oldest_enqueued_at=oldest,
                seconds_since_last_delivery=seconds_since_last_delivery,
                dropped_total=stats.dropped,
                flush_failures=stats.flush_failures,
            )
        try:
            row = self._read_outbox_heartbeat_row()
        except Exception as exc:
            context = {
                "error_class": type(exc).__name__,
                "error_message": str(exc)[:500],
                "retryable": is_transient_store_error(exc),
            }
            if context["retryable"]:
                # This read is advisory and fail-closed: /status.json publishes
                # `unreachable`, while the fleet freshness checker owns paging
                # after a sustained failure. A cold regional Spanner session can
                # exceed this deliberately short budget without breaking a
                # customer request, so do not manufacture two Error Reporting
                # groups from gRPC's chained timeout traceback.
                log.warning(
                    "spanner.operational_analytics_outbox_freshness_degraded",
                    extra=context,
                )
            else:
                log.exception(
                    "spanner.operational_analytics_outbox_freshness_failed",
                    extra=context,
                )
            return OutboxFreshness.unavailable(BACKEND_SPANNER, REASON_UNREACHABLE)
        if row is None:
            log.warning(
                "spanner.operational_analytics_outbox_heartbeat_missing",
                extra={"kind": OUTBOX_HEARTBEAT_KIND, "id": OUTBOX_HEARTBEAT_ID},
            )
            return OutboxFreshness.unavailable(BACKEND_SPANNER, REASON_POLLER_STALE)
        body, committed_raw = row
        try:
            heartbeat = OutboxHeartbeat.parse(body)
            committed_at = _heartbeat_commit_time(committed_raw)
        except ValueError as exc:
            log.exception(
                "spanner.operational_analytics_outbox_heartbeat_invalid",
                extra={"error_message": str(exc)[:500]},
            )
            return OutboxFreshness.unavailable(BACKEND_SPANNER, REASON_POLLER_STALE)
        now = dt.datetime.now(dt.UTC)
        # The server's commit time is the clock. `observed_at` is the poller's
        # own stamp and stays in the body for diagnostics (its distance from the
        # commit is the poller's write lag); it must not decide freshness.
        age_seconds = (now - committed_at).total_seconds()
        if age_seconds > OUTBOX_HEARTBEAT_MAX_AGE_SECONDS:
            log.warning(
                "spanner.operational_analytics_outbox_heartbeat_stale",
                extra={
                    "age_seconds": round(age_seconds, 3),
                    "max_age_seconds": OUTBOX_HEARTBEAT_MAX_AGE_SECONDS,
                    "committed_at": committed_at.isoformat(),
                    "observed_at": heartbeat.observed_at.isoformat(),
                    "poller": heartbeat.poller,
                },
            )
            return OutboxFreshness.unavailable(BACKEND_SPANNER, REASON_POLLER_STALE)
        return OutboxFreshness(
            backend=BACKEND_SPANNER,
            oldest_enqueued_at=heartbeat.oldest_live_commit_ts,
            seconds_since_last_delivery=(
                None
                if heartbeat.last_delivery_at is None
                else max(0.0, (now - heartbeat.last_delivery_at).total_seconds())
            ),
        )

    def _read_outbox_heartbeat_row(self) -> tuple[str, Any] | None:
        """The poller's heartbeat ``(body, updated_at)``, or ``None`` if never written.

        One statement, one snapshot: a primary-key point read of the dedicated
        `tr_operational_outbox_heartbeat` row UNION ALL the legacy
        `tr_entities` row, so reading both costs no extra round trip and the two
        are compared at one timestamp. `_newest_heartbeat_row` picks between
        them. If the dedicated table does not exist yet (a control plane that
        reached production before its migration), the statement fails with
        "Table not found" and the legacy row is read alone, in a second
        snapshot, inside what is left of the SAME budget: the whole call stays
        within `OUTBOX_FRESHNESS_TIMEOUT_SECONDS`, and a budget already spent
        raises `StoreUnavailable`, i.e. `unreachable`. Any other failure
        propagates unchanged. Not `_read_entity`: that helper has no timeout,
        and this is the one caller that must not wait. ``updated_at`` is
        returned raw; the caller validates it, because a malformed row is
        `poller_stale`, not `unreachable`.
        """
        deadline = time.monotonic() + OUTBOX_FRESHNESS_TIMEOUT_SECONDS
        params = {"kind": OUTBOX_HEARTBEAT_KIND, "id": OUTBOX_HEARTBEAT_ID}
        param_types = {
            "kind": self._param_types.STRING,
            "id": self._param_types.STRING,
        }
        try:
            with self._database.snapshot() as snapshot:
                rows = list(
                    snapshot.execute_sql(
                        "SELECT body, updated_at, TRUE AS dedicated "
                        "FROM tr_operational_outbox_heartbeat WHERE id=@id "
                        "UNION ALL "
                        "SELECT body, updated_at, FALSE AS dedicated "
                        "FROM tr_entities WHERE kind=@kind AND id=@id",
                        params=params,
                        param_types=param_types,
                        timeout=OUTBOX_FRESHNESS_TIMEOUT_SECONDS,
                    )
                )
        except Exception as exc:
            if not _is_heartbeat_table_missing(exc):
                raise
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise StoreUnavailable(
                    "operational outbox heartbeat read budget exhausted"
                ) from exc
            log.warning(
                "spanner.operational_analytics_outbox_heartbeat_table_missing",
                extra={"table": OUTBOX_HEARTBEAT_TABLE},
            )
            with self._database.snapshot() as snapshot:
                rows = list(
                    snapshot.execute_sql(
                        "SELECT body, updated_at, FALSE AS dedicated "
                        "FROM tr_entities WHERE kind=@kind AND id=@id",
                        params=params,
                        param_types=param_types,
                        timeout=remaining,
                    )
                )
        return _newest_heartbeat_row(rows)

    def record_synthetic_probe_sample(self, sample: SyntheticProbeSample) -> None:
        # The durable outbox is the only path a sample takes to ClickHouse.
        # A store without one cannot record monitoring data; say so instead
        # of dropping the sample.
        if self._operational_analytics_outbox is None:
            raise RuntimeError("operational analytics outbox is not configured")
        try:
            self._operational_analytics_outbox.enqueue_synthetic(sample)
        except Exception as exc:
            log.exception(
                "spanner.operational_analytics_synthetic_enqueue_failed",
                extra={
                    "sample_id": sample.id,
                    "probe_type": sample.probe_type,
                    "target": sample.target,
                    "error_class": type(exc).__name__,
                    "error_message": str(exc)[:500],
                    "retryable": True,
                },
            )
            raise

    def synthetic_probe_samples(
        self,
        *,
        date: str | None = None,
        target: str | None = None,
        probe_type: str | None = None,
        monitor_region: str | None = None,
        limit: int = 1000,
    ) -> list[SyntheticProbeSample]:
        return self._require_operational_analytics().synthetic_samples(
            date=date,
            target=target,
            probe_type=probe_type,
            monitor_region=monitor_region,
            limit=limit,
        )

    def synthetic_rollups(
        self,
        *,
        period: str | None = None,
        since: str | None = None,
        until: str | None = None,
        include_histograms: bool = True,
        limit: int = 1000,
    ) -> list[SyntheticRollup]:
        return self._require_operational_analytics().synthetic_rollups(
            period=period,
            since=since,
            until=until,
            include_histograms=include_histograms,
            limit=limit,
        )

    def reconcile_generation_activity(
        self,
        workspace_id: str,
        *,
        date: str | None = None,
        limit: int = 1000,
    ) -> int:
        return self.generation_store.reconcile_activity(workspace_id, date=date, limit=limit)

    def hit_rate_limit(
        self,
        *,
        namespace: str,
        subject: str,
        limit: int,
        window_seconds: int,
        now: dt.datetime | None = None,
    ) -> RateLimitHit:
        return self.rate_limit_store.hit(
            namespace=namespace,
            subject=subject,
            limit=limit,
            window_seconds=window_seconds,
            now=now,
        )

    def put_ephemeral_marker(
        self,
        *,
        namespace: str,
        subject: str,
        value: str,
        ttl_seconds: int,
        now: dt.datetime | None = None,
    ) -> None:
        self.rate_limit_store.put_marker(
            namespace=namespace, subject=subject, value=value, ttl_seconds=ttl_seconds, now=now,
        )

    def get_ephemeral_marker(
        self, *, namespace: str, subject: str, now: dt.datetime | None = None,
    ) -> str | None:
        return self.rate_limit_store.get_marker(namespace=namespace, subject=subject, now=now)

    def get_pool_book_mark(self, book_id: str) -> int | None:
        validated_id = check_pool_book_id(book_id)
        row = self._read_entity(POOL_BOOK_MARK_KIND, validated_id, dict)
        if row is None:
            return None
        return parse_pool_book_mark(row)

    def put_pool_book_mark(self, book_id: str, mark: int) -> None:
        validated_id = check_pool_book_id(book_id)
        body = pool_book_mark_body(mark)
        self._write_entity(POOL_BOOK_MARK_KIND, validated_id, body)

    def get_pool_rounds_paused(self) -> bool:
        row = self._read_entity(POOL_ROUNDS_PAUSE_KIND, POOL_ROUNDS_PAUSE_ID, dict)
        if row is None:
            return False
        return parse_pool_rounds_pause(row)

    def put_pool_rounds_paused(self, paused: bool) -> None:
        body = pool_rounds_pause_body(paused)
        self._write_entity(POOL_ROUNDS_PAUSE_KIND, POOL_ROUNDS_PAUSE_ID, body)

    # Wallet/verification/email-block delegations. The actual logic lives in
    # storage_gcp_wallet_challenges / _verification_tokens / _email_blocks
    # so this module stays focused on the core ledger. Mirrors InMemoryStore.
    def create_wallet_challenge(
        self,
        *,
        address: str,
        message: str,
        ttl_seconds: int,
        raw_nonce: str | None = None,
    ) -> tuple[str, WalletChallenge]:
        return self.wallet_challenges.create(
            address=address,
            message=message,
            ttl_seconds=ttl_seconds,
            raw_nonce=raw_nonce,
        )

    def consume_wallet_challenge(
        self, raw_nonce: str, *, accepts: Callable[[WalletChallenge], bool] | None = None,
    ) -> WalletChallenge | None:
        return self.wallet_challenges.consume(raw_nonce, accepts=accepts)

    def create_verification_token(
        self,
        *,
        user_id: str,
        purpose: str,
        ttl_seconds: int,
    ) -> tuple[str, VerificationToken]:
        return self.verification_tokens.create(
            user_id=user_id, purpose=purpose, ttl_seconds=ttl_seconds
        )

    def consume_verification_token(
        self, raw_token: str, *, purpose: str
    ) -> VerificationToken | None:
        return self.verification_tokens.consume(raw_token, purpose=purpose)

    def block_email_sending(
        self,
        *,
        email: str,
        reason: str,
        bounce_type: str | None = None,
        feedback_id: str | None = None,
        mail_class: str | None = None,
        sender_profile: str | None = None,
        acquisition_source: str | None = None,
        acquisition_medium: str | None = None,
        acquisition_campaign: str | None = None,
    ) -> EmailSendBlock:
        return self.email_blocks.block(
            email=email,
            reason=reason,
            bounce_type=bounce_type,
            feedback_id=feedback_id,
            mail_class=mail_class,
            sender_profile=sender_profile,
            acquisition_source=acquisition_source,
            acquisition_medium=acquisition_medium,
            acquisition_campaign=acquisition_campaign,
        )

    def is_email_blocked(self, email: str) -> bool:
        return self.email_blocks.is_blocked(email)

    def get_email_block(self, email: str) -> EmailSendBlock | None:
        return self.email_blocks.get(email)

    def record_sns_message_once(self, message_id: str) -> bool:
        return self.email_blocks.record_message_once(message_id)

    def claim_starter_session(
        self, session_key: str, workspace_id: str, *, now: int, window_seconds: int, record: bool = True,
    ) -> str | None:
        # A plain read answers the common cases (this workspace already holds the
        # session, or another one does) without a read-write transaction.
        claim = self._read_entity(STARTER_SESSION_KIND, session_key, dict)
        holder = starter_session_holder(claim, workspace_id, now=now, window_seconds=window_seconds)
        if (
            not record
            or holder is not None
            or not starter_session_needs_write(claim, workspace_id, now=now, window_seconds=window_seconds)
        ):
            return holder

        def txn(transaction: Any) -> str | None:
            current = self._read_entity_tx(transaction, STARTER_SESSION_KIND, session_key, dict)
            found = starter_session_holder(current, workspace_id, now=now, window_seconds=window_seconds)
            if found is None and starter_session_needs_write(current, workspace_id, now=now, window_seconds=window_seconds):
                self._write_entity_tx(
                    transaction, STARTER_SESSION_KIND, session_key,
                    {"workspace_id": workspace_id, "at": now},
                )
            return found

        return self._run_in_transaction(txn)

    def claim_retirement_notices(
        self, workspace_id: str, retirement_ids: list[str], *, occurred_at: str,
    ) -> list[str]:
        def txn(transaction: Any) -> list[str]:
            notices = self._read_entity_tx(
                transaction, "retirement_notice", workspace_id, dict,
            ) or {}
            claimed = sorted(set(retirement_ids) - notices.keys())
            if claimed:
                notices.update(dict.fromkeys(claimed, occurred_at))
                self._write_entity_tx(transaction, "retirement_notice", workspace_id, notices)
            return claimed

        return self._run_in_transaction(txn)

    def reserved_resale_position_page(self, *, cursor: str | None = None, limit: int = 100) -> dict[str, Any]:
        if not 1 <= limit <= 100:
            raise ValueError("Invalid reservation page size")
        # Bounded primary-key range, never a JSON/body predicate or table scan.
        with self._database.snapshot() as snapshot:
            rows = snapshot.execute_sql(
                "SELECT id FROM tr_entities WHERE kind=@kind AND id>@cursor ORDER BY id LIMIT @limit",
                params={"kind": "nyte_position", "cursor": cursor or "", "limit": limit + 1},
                param_types={"kind": self._param_types.STRING, "cursor": self._param_types.STRING,
                             "limit": self._param_types.INT64},
            )
            ids = [row[0] for row in rows]
            return {"ids": ids[:limit], "cursor": ids[limit - 1] if len(ids) > limit else None}

    def reserved_resale(self, command: dict[str, Any]) -> dict[str, Any]:
        from trusted_router.storage_resale import execute

        def txn(tx: Any) -> dict[str, Any]:
            lock = self._read_entity_tx(tx, "nyte_mutex", "v1", dict) or {}
            self._write_entity_tx(tx, "nyte_mutex", "v1", {"revision": lock.get("revision", 0) + 1})
            return execute(
                lambda kind, key: self._read_entity_tx(tx, kind, key, dict) or {},
                lambda kind, key, row: self._write_entity_tx(tx, kind, key, row),
                command,
            )

        return self._run_in_transaction(txn)

    def claim_reserved_notification(self, session_id: str, owner: str, *, now: int) -> tuple[str, int]:
        def txn(tx: Any) -> tuple[str, int]:
            row = self._read_entity_tx(tx, "reserved_notification", session_id, dict) or {}
            purchase_completed_at = int(row.get("purchase_completed_at", now))
            if row.get("sent"):
                return "sent", purchase_completed_at
            if row.get("lease_until", 0) > now:
                return "busy", purchase_completed_at
            self._write_entity_tx(tx, "reserved_notification", session_id, {
                "owner": owner, "lease_until": now + 120, "sent": False,
                "purchase_completed_at": purchase_completed_at,
            })
            return "claimed", purchase_completed_at

        return self._run_in_transaction(txn)

    def finish_reserved_notification(self, session_id: str, owner: str, *, sent: bool) -> None:
        def txn(tx: Any) -> None:
            row = self._read_entity_tx(tx, "reserved_notification", session_id, dict) or {}
            if row.get("owner") == owner:
                row.update(sent=sent, lease_until=0)
                self._write_entity_tx(tx, "reserved_notification", session_id, row)

        self._run_in_transaction(txn)

    def managed_key_promoted(self, provider: str, generation: str) -> bool:
        return self._read_entity("managed_key_promotion", f"{provider}#{generation}", dict) is not None

    def record_managed_key_promotion(self, provider: str, generation: str) -> None:
        # Same value on all deliveries. No inverse operation or TTL.
        self._write_entity("managed_key_promotion", f"{provider}#{generation}", {"promoted": True})

    def record_webhook_event_once(self, source: str, event_id: str) -> bool:
        entity_id = f"{source}#{event_id}"

        def txn(transaction: Any) -> bool:
            existing = self._read_entity_tx(transaction, "webhook_event", entity_id, dict)
            if existing is not None:
                return False
            self._write_entity_tx(
                transaction,
                "webhook_event",
                entity_id,
                {"created_at": iso_now()},
            )
            return True

        return self._run_in_transaction(txn)

    def webhook_event_recorded(self, source: str, event_id: str) -> bool:
        return self._read_entity("webhook_event", f"{source}#{event_id}", dict) is not None

    def _resolve_user_identifier(self, identifier: str) -> str | None:
        user = self._read_entity("user", identifier, User)
        if user is not None:
            return user.id
        email_user = self._read_entity("email_user", _normalize_email(identifier), dict)
        if email_user:
            return str(email_user["user_id"])
        return None

    def observe_receipt_key(
        self,
        record: ReceiptKey,
        *,
        refresh_last_seen: bool = True,
    ) -> ReceiptKeyWriteOutcome:
        same_kid = self.list_receipt_keys(limit=1, kid=record.kid)
        if same_kid and receipt_key_kid_collides(same_kid[0], record):
            return "conflict"
        validated, outcome = merge_receipt_key_observation(None, record)
        if validated is None or outcome != "appended":
            return outcome
        entity_id = receipt_key_entity_id(validated.kid, validated.att_sha256)
        if not refresh_last_seen:
            settled = self._stored_history_outcome(entity_id, validated)
            if settled is not None:
                return settled

        def txn(transaction: Any) -> ReceiptKeyWriteOutcome:
            legacy = self._read_entity_tx(
                transaction, RECEIPT_KEY_KIND, validated.kid, ReceiptKey
            )
            if legacy is not None:
                legacy = with_receipt_attestation_sha256(legacy)
                legacy_id = receipt_key_entity_id(legacy.kid, legacy.att_sha256)
                self._write_receipt_key_tx(transaction, legacy_id, legacy)
                self._delete_entities_tx(transaction, RECEIPT_KEY_KIND, [validated.kid])
            existing = self._read_entity_tx(
                transaction, RECEIPT_KEY_KIND, entity_id, ReceiptKey
            )
            merged, outcome = merge_receipt_key_observation(
                existing,
                validated,
                refresh_last_seen=refresh_last_seen,
            )
            if merged is not None and outcome in {"appended", "refreshed"}:
                self._write_receipt_key_tx(transaction, entity_id, merged)
            return outcome

        return cast(ReceiptKeyWriteOutcome, self._run_in_transaction(txn))

    def _stored_history_outcome(
        self, entity_id: str, observed: ReceiptKey
    ) -> ReceiptKeyWriteOutcome | None:
        """What re-observing a stored history document does, read from a snapshot.

        The collector re-observes every history document on every run, and once
        a document is stored that observation writes nothing. Finding that out
        inside a read-write transaction committed several hundred empty
        transactions an hour. What the decision reads never changes once the
        row exists (its attestation, its kind and its key), so a snapshot gives
        the answer the transaction would give.

        None means the transaction is still needed: the document is not stored
        yet, or a legacy row for its kid is waiting to be migrated.
        """
        with self._database.snapshot(multi_use=True) as snapshot:
            legacy = self._read_entity_from(
                snapshot, RECEIPT_KEY_KIND, observed.kid, ReceiptKey
            )
            if legacy is not None:
                return None
            stored = self._read_entity_from(
                snapshot, RECEIPT_KEY_KIND, entity_id, ReceiptKey
            )
        if stored is None:
            return None
        _, outcome = merge_receipt_key_observation(
            stored, observed, refresh_last_seen=False
        )
        return outcome

    def list_receipt_keys(
        self,
        *,
        limit: int = 5_000,
        kid: str | None = None,
        after: tuple[str, str] | None = None,
        phase: str | None = None,
        legacy_after: str | None = None,
    ) -> list[ReceiptKey]:
        bounded = max(0, min(limit, 10_000))
        params: dict[str, Any] = {"kind": RECEIPT_KEY_KIND, "limit": bounded}
        param_types = {
            "kind": self._param_types.STRING,
            "limit": self._param_types.INT64,
        }
        after_pair = after or ("", "")
        if phase != "l":
            params.update(
                {"after_kid": after_pair[0], "after_att_sha256": after_pair[1]}
            )
            param_types.update(
                {
                    "after_kid": self._param_types.STRING,
                    "after_att_sha256": self._param_types.STRING,
                }
            )
        if phase == "v":
            query = (
                "SELECT body FROM "
                "tr_entities@{FORCE_INDEX=tr_receipt_key_versions} "
                "WHERE kid IS NOT NULL AND att_sha256 IS NOT NULL AND kind=@kind AND "
                "(kid>@after_kid OR "
                "(kid=@after_kid AND att_sha256>@after_att_sha256)) "
                "ORDER BY kid, att_sha256 LIMIT @limit"
            )
        elif phase == "l":
            params["legacy_after"] = legacy_after or ""
            param_types["legacy_after"] = self._param_types.STRING
            query = (
                "SELECT body FROM tr_entities WHERE kind=@kind "
                "AND id>@legacy_after AND (kid IS NULL OR att_sha256 IS NULL) "
                "ORDER BY id LIMIT @limit"
            )
        elif phase is not None:
            raise ValueError(f"unknown receipt-key pagination phase: {phase!r}")
        elif kid is not None:
            params["kid"] = kid
            param_types["kid"] = self._param_types.STRING
            query = (
                "WITH versioned AS (SELECT body FROM "
                "tr_entities@{FORCE_INDEX=tr_receipt_key_versions} "
                "WHERE kid=@kid AND kid IS NOT NULL AND att_sha256 IS NOT NULL "
                "AND kind=@kind AND (kid>@after_kid OR "
                "(kid=@after_kid AND att_sha256>@after_att_sha256)) "
                "ORDER BY kid, att_sha256 LIMIT @limit), "
                "legacy AS (SELECT body FROM tr_entities WHERE kind=@kind AND id=@kid "
                "AND (kid IS NULL OR att_sha256 IS NULL) LIMIT @limit) "
                "SELECT body FROM versioned UNION ALL SELECT body FROM legacy"
            )
        else:
            # GoogleSQL structs have no ordering comparisons, and Spanner's
            # PostgreSQL dialect rejects row-value comparisons (RowCompareExpr),
            # so both backends spell out the same lexicographic predicate.
            query = (
                "WITH versioned AS (SELECT body FROM "
                "tr_entities@{FORCE_INDEX=tr_receipt_key_versions} "
                "WHERE kid IS NOT NULL AND att_sha256 IS NOT NULL AND kind=@kind AND "
                "(kid>@after_kid OR "
                "(kid=@after_kid AND att_sha256>@after_att_sha256)) "
                "ORDER BY kid, att_sha256 LIMIT @limit), "
                "legacy AS (SELECT body FROM tr_entities WHERE kind=@kind "
                "AND id>=@after_kid AND (kid IS NULL OR att_sha256 IS NULL) "
                "ORDER BY id LIMIT @limit) "
                "SELECT body FROM versioned UNION ALL SELECT body FROM legacy"
            )
        with self._database.snapshot() as snapshot:
            rows: list[ReceiptKey] = []
            known = {field.name for field in dataclasses.fields(ReceiptKey)}
            raw_rows = snapshot.execute_sql(query, params=params, param_types=param_types)
            for raw_row in raw_rows:
                data = json.loads(raw_row[0])
                rows.append(
                    ReceiptKey(**{key: value for key, value in data.items() if key in known})
                )
        return ordered_receipt_key_page(
            rows,
            limit=bounded,
            kid=kid,
            after=after if phase != "l" else None,
        )

    def backfill_receipt_key_versions_page(
        self,
        *,
        after: str | None = None,
        limit: int = 100,
    ) -> list[str]:
        """Populate one transactionally bounded page of legacy projections."""

        bounded = max(1, min(limit, 1_000))

        def txn(transaction: Any) -> list[str]:
            rows = transaction.execute_sql(
                "SELECT id, body FROM tr_entities WHERE kind=@kind AND id>@after "
                "AND (kid IS NULL OR att_sha256 IS NULL) ORDER BY id LIMIT @limit",
                params={
                    "kind": RECEIPT_KEY_KIND,
                    "after": after or "",
                    "limit": bounded,
                },
                param_types={
                    "kind": self._param_types.STRING,
                    "after": self._param_types.STRING,
                    "limit": self._param_types.INT64,
                },
                # A deploy step runs this; a read with no deadline once hung the
                # deploy for hours (2026-11-24). Seek on (kind, id), low priority.
                timeout=RECEIPT_KEY_BACKFILL_PAGE_TIMEOUT_SECONDS,
                request_options={"priority": "PRIORITY_LOW"},
            )
            known = {field.name for field in dataclasses.fields(ReceiptKey)}
            updated: list[str] = []
            for entity_id, raw in rows:
                data = json.loads(raw)
                record = with_receipt_attestation_sha256(
                    ReceiptKey(**{key: value for key, value in data.items() if key in known})
                )
                self._write_receipt_key_tx(transaction, str(entity_id), record)
                updated.append(str(entity_id))
            return updated

        return cast(list[str], self._run_in_transaction(txn))

    def _write_receipt_key_tx(
        self,
        transaction: Any,
        entity_id: str,
        value: ReceiptKey,
    ) -> None:
        transaction.insert_or_update(
            table=self.entity_table,
            columns=("kind", "id", "body", "kid", "att_sha256", "updated_at"),
            values=[
                (
                    RECEIPT_KEY_KIND,
                    entity_id,
                    _json_body(value),
                    value.kid,
                    value.att_sha256,
                    self._spanner.COMMIT_TIMESTAMP,
                )
            ],
        )

    def observe_gateway_boot(self, record: GatewayBoot) -> GatewayBoot:
        def txn(transaction: Any) -> GatewayBoot:
            existing = self._read_entity_tx(
                transaction, GATEWAY_BOOT_KIND, record.kid, GatewayBoot
            )
            merged = merge_gateway_boot(existing, record)
            self._write_entity_tx(transaction, GATEWAY_BOOT_KIND, record.kid, merged)
            return merged

        return cast(GatewayBoot, self._run_in_transaction(txn))

    def get_gateway_boot(self, kid: str) -> GatewayBoot | None:
        return self._read_entity(GATEWAY_BOOT_KIND, kid, GatewayBoot)

    def advance_stage_d_policy_watermark(
        self,
        *,
        plane: str,
        sequence: int,
        updated_at: dt.datetime,
    ) -> bool:
        from trusted_router.storage_gcp_stage_d_policy import (
            advance_stage_d_policy_watermark,
        )

        return advance_stage_d_policy_watermark(
            self._database,
            self._param_types,
            plane=plane,
            sequence=sequence,
            updated_at=updated_at,
        )

    def get_stage_d_policy_watermark(self, *, plane: str) -> int | None:
        from trusted_router.storage_gcp_stage_d_policy import (
            get_stage_d_policy_watermark,
        )

        return get_stage_d_policy_watermark(
            self._database,
            self._param_types,
            plane=plane,
        )

    def get_company_affiliation_document(self, document_id: str) -> dict[str, Any] | None:
        from trusted_router.company_affiliations import ENTITY_KIND

        return self._read_entity(ENTITY_KIND, document_id, dict)

    def get_company_affiliation_directory(self) -> Any:
        from trusted_router.company_affiliations import directory_for_store

        return directory_for_store(self)

    def publish_company_affiliation_documents(
        self, documents: dict[str, dict[str, Any]], *, expected_revision: str | None,
    ) -> None:
        from trusted_router.company_affiliations import ENTITY_KIND, validate_documents

        validate_documents(documents)

        def txn(transaction: Any) -> None:
            current = self._read_entity_tx(transaction, ENTITY_KIND, "current", dict) or {}
            if current.get("revision") != expected_revision:
                raise StoreConflict("Company affiliation directory changed during import")
            for document_id, document in documents.items():
                self._write_entity_tx(transaction, ENTITY_KIND, document_id, document)

        run_in_transaction_with_retry(self._database, txn)
        self._company_affiliation_directory = None

    def _read_entity(self, kind: str, entity_id: str, cls: type[T]) -> T | None:
        # This generic helper serves membership, key, and workspace authorization
        # reads as well as display reads, so weakening it globally is unsafe.
        with self._database.snapshot() as snapshot:
            return self._read_entity_from(snapshot, kind, entity_id, cls)

    def _run_in_transaction(
        self, func: Any, *, attempts: int = 8, read_lock_mode: Any = None
    ) -> Any:
        """Bounded ABORTED-retry wrapper around Spanner run_in_transaction.

        Thin instance shim over storage_gcp_io.run_in_transaction_with_retry so
        the store's many call sites stay terse; the shared helper documents the
        hot-row-contention rationale and the caller-idempotency contract.
        """
        return run_in_transaction_with_retry(
            self._database, func, attempts=attempts, read_lock_mode=read_lock_mode
        )

    def _read_entity_tx(
        self, transaction: Any, kind: str, entity_id: str, cls: type[T]
    ) -> T | None:
        return self._read_entity_from(transaction, kind, entity_id, cls)

    def _read_entity_from(
        self, reader: Any, kind: str, entity_id: str, cls: type[T],
        *, timeout: float | None = None,
    ) -> T | None:
        rpc_options: dict[str, Any] = {} if timeout is None else {
            "timeout": timeout, "retry": None,
            "request_options": {"priority": "PRIORITY_LOW"},
        }
        rows = list(
            reader.execute_sql(
                "SELECT body FROM tr_entities WHERE kind=@kind AND id=@id",
                params={"kind": kind, "id": entity_id},
                param_types={
                    "kind": self._param_types.STRING,
                    "id": self._param_types.STRING,
                },
                **rpc_options,
            )
        )
        if not rows:
            return None
        return _entity_from_body(json.loads(rows[0][0]), cls)

    def _list_entities(
        self,
        kind: str,
        *,
        cls: type[T],
        prefix: str | None = None,
        suffix: str | None = None,
        limit: int | None = None,
    ) -> list[T]:
        where = "kind=@kind"
        params: dict[str, Any] = {"kind": kind}
        param_types: dict[str, Any] = {"kind": self._param_types.STRING}
        if prefix is not None:
            where += " AND STARTS_WITH(id, @prefix)"
            params["prefix"] = prefix
            param_types["prefix"] = self._param_types.STRING
        if suffix is not None:
            where += " AND ENDS_WITH(id, @suffix)"
            params["suffix"] = suffix
            param_types["suffix"] = self._param_types.STRING
        suffix_sql = " ORDER BY id"
        if limit is not None:
            suffix_sql += " LIMIT @limit"
            params["limit"] = int(limit)
            param_types["limit"] = self._param_types.INT64
        # Membership and provider-access checks share this generic list helper;
        # a blanket stale policy here could preserve revoked authorization.
        with self._database.snapshot() as snapshot:
            rows = snapshot.execute_sql(
                f"SELECT body FROM tr_entities WHERE {where}{suffix_sql}",  # noqa: S608 - where/suffix are built from fixed predicates; values are bound params.
                params=params,
                param_types=param_types,
            )
            return [_entity_from_body(json.loads(row[0]), cls) for row in rows]

    def _write_entity(self, kind: str, entity_id: str, value: Any) -> None:
        with self._database.batch() as batch:
            self._write_entity_batch(batch, kind, entity_id, value)

    def _write_entity_batch(self, batch: Any, kind: str, entity_id: str, value: Any) -> None:
        batch.insert_or_update(
            table=self.entity_table,
            columns=("kind", "id", "body", "updated_at"),
            values=[(kind, entity_id, _json_body(value), self._spanner.COMMIT_TIMESTAMP)],
        )

    def _write_entity_tx(self, transaction: Any, kind: str, entity_id: str, value: Any) -> None:
        transaction.insert_or_update(
            table=self.entity_table,
            columns=("kind", "id", "body", "updated_at"),
            values=[(kind, entity_id, _json_body(value), self._spanner.COMMIT_TIMESTAMP)],
        )

    def _delete_entities(self, kind: str, entity_ids: list[str]) -> None:
        with self._database.batch() as batch:
            batch.delete(
                self.entity_table,
                self._spanner.KeySet(keys=[(kind, entity_id) for entity_id in entity_ids]),
            )

    def _delete_entities_tx(self, transaction: Any, kind: str, entity_ids: list[str]) -> None:
        transaction.delete(
            self.entity_table,
            self._spanner.KeySet(keys=[(kind, entity_id) for entity_id in entity_ids]),
        )


def _entity_from_body(data: Any, cls: type[T]) -> T:
    """Build an entity from its stored JSON body.

    Forward/back-compat: a row may carry fields this release's class does not
    know (written by a newer release, or by a removed feature, such as the
    multi-key BYOK fields `default_key_id` and `additional_keys`). Extras are
    dropped instead of failing the read; point reads and lists agree."""
    if cls is dict:
        return cast(T, data)
    if dataclasses.is_dataclass(cls):
        known = {f.name for f in dataclasses.fields(cls)}
        if data.keys() - known:
            data = {key: value for key, value in data.items() if key in known}
    return cls(**data)
