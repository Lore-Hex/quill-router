"""Postgres implementation of the portable Store contract, increment 1.

The generic ``tr_entities`` table mirrors the Spanner adapter's entity model.
Money remains in typed tables and is changed only with conditional DML.
Fresh scoped reservations also insert the full legacy pointer during rollout;
legacy fallback adoption checks ownership and leaves that pointer unchanged.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import time
import uuid
from collections.abc import Callable
from functools import lru_cache
from pathlib import Path
from typing import Any, ClassVar, Literal, Never, TypeVar, cast

import psycopg
from psycopg import pq
from psycopg.abc import AdaptContext, Buffer
from psycopg.abc import Loader as PsycopgLoader
from psycopg.adapt import Loader
from psycopg.types.numeric import Int8
from psycopg_pool import ConnectionPool

from trusted_router import credit_transfer, pool_budget
from trusted_router.creator_identity import validate_creator_username
from trusted_router.credit_transfer import (
    CreditTransferConflict,
    validate_amount,
    validate_outcome,
    validate_transfer_id,
)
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
    require_remembered_refusal_id,
)
from trusted_router.operational_analytics_freshness import (
    BACKEND_DIRECT,
    BACKEND_POSTGRES,
    REASON_NOT_CONFIGURED,
    REASON_UNREACHABLE,
    OutboxFreshness,
)
from trusted_router.postgres_dsn import (
    aws_dsql_connection_details,
    dsql_token_is_admin,
)
from trusted_router.prepaid_usage import checked_prepaid_generation
from trusted_router.receipt_keys import (
    RECEIPT_KEY_KIND,
    ReceiptKeyWriteOutcome,
    merge_receipt_key_observation,
    ordered_receipt_key_page,
    receipt_key_entity_id,
    receipt_key_kid_collides,
    with_receipt_attestation_sha256,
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
from trusted_router.scopes import validate_api_key_scopes
from trusted_router.security import (
    hash_api_key,
    key_label,
    lookup_hash_api_key,
    new_api_key,
    new_hash_salt,
    new_key_id,
    verify_api_key,
)
from trusted_router.spend_windows import (
    KeyLimitExceeded,
    KeyLimitReserveResult,
    KeyWindowLimitDecision,
    KeyWindowLimitExceeded,
    decide_key_window_limits,
    window_floors,
)
from trusted_router.storage_auth_context import build_session_auth_context
from trusted_router.storage_codec import json_body
from trusted_router.storage_custom_models import normalize_user_provided_model_id
from trusted_router.storage_errors import (
    DeferredSettlementCapReached,
    StoreConflict,
    StoreUnavailable,
    is_duplicate_key_error,
)
from trusted_router.storage_gcp_codec import (
    SIGNUP_CREDIT_DOMAIN_KIND,
    STARTER_SESSION_KIND,
    byok_id,
    email_domain,
    member_id,
    normalize_email,
    starter_session_holder,
    starter_session_needs_write,
    workspace_key_id,
)
from trusted_router.storage_gcp_counters import credit_shard_count, distribute_credit_amount
from trusted_router.storage_key_patch import (
    TYPED_LIMIT_PATCH_FIELDS,
    StrictKeyFirstLimit,
    apply_key_patch,
    has_spend_limit,
)
from trusted_router.storage_key_usage import (
    CHAT_BROWSER_KEY_INDEX_KIND,
    api_key_from_json,
    api_key_usage_snapshot,
    chat_browser_key_index_body,
    chat_browser_key_index_expired,
    chat_browser_key_index_id,
    chat_browser_key_index_prefix,
    chat_browser_key_index_upper,
    is_users_chat_browser_key,
)
from trusted_router.storage_legacy_trust import trust_program_armed
from trusted_router.storage_models import (
    EMAIL_ATTACH_ALREADY_VERIFIED,
    EMAIL_ATTACH_ATTACHED,
    EMAIL_ATTACH_MISSING_USER,
    EMAIL_ATTACH_TAKEN,
    FUTURE_SAMPLE_SKEW_SECONDS,
    MANAGER_ROLES,
    TOPUP_FAILURE_EMAIL_USER_KIND,
    TOPUP_FAILURE_NOTICE_KIND,
    AcquisitionAttribution,
    ActivationReminderTask,
    AdverseTrustEvent,
    AdverseTrustResult,
    AmbiguousGatewayRequestId,
    ApiKey,
    ApiKeyAuthContext,
    ApiKeyUsageSnapshot,
    AuthSession,
    BedrockGroupBuyAggregate,
    BedrockGroupBuyPledge,
    BedrockGroupBuyPublicMessage,
    BroadcastDeliveryJob,
    BroadcastDestination,
    ByokProviderConfig,
    ConsentRequest,
    CreditAccount,
    CreditMovement,
    CreditProvenance,
    CreditTransfer,
    CustomModel,
    EarningsCashout,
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
    ReceiptKey,
    Reservation,
    RoutablePayoutProfile,
    SessionAuthContext,
    SignupResult,
    SocialRewardEnrollment,
    SyntheticProbeSample,
    SyntheticRollup,
    TopupFailureEmailClaim,
    TopupFailureEmailUser,
    TopupFailureNotice,
    TrustEvent,
    TrustInboxRow,
    TrustOverride,
    User,
    UserProvidedModel,
    VerificationToken,
    VideoJob,
    WalletChallenge,
    Workspace,
    _is_byok,
    _is_expired,
    apply_topup_failure_email_claim,
    apply_topup_failure_email_release,
    apply_topup_failure_notice,
    apply_topup_session_expired,
    can_claim_topup_failure_notice,
    document_pause_causes,
    federated_api_key_from_record,
    federated_workspace_from_record,
    format_topup_failure_timestamp,
    iso_now,
    merge_gateway_boot,
    normalize_provider_access_role,
    normalize_provider_access_slug,
    owner_workspace_record,
    refreshed_shadow,
    shard_pause_causes,
    topup_failure_recipient_eligible,
    utcnow,
)
from trusted_router.storage_oauth_apps import apply_oauth_app_patch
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
from trusted_router.storage_postgres_group_buy import PostgresBedrockGroupBuy
from trusted_router.storage_postgres_operational_analytics_outbox import (
    PostgresOperationalAnalyticsOutbox,
)
from trusted_router.storage_rate_limits import marker_entity_id, marker_row, marker_value
from trusted_router.storage_user_access import apply_user_block
from trusted_router.storage_video_jobs import (
    VIDEO_CONTENT_RETENTION_SECONDS,
    VIDEO_SUBMISSION_TIMEOUT_SECONDS,
    _is_due,
    _iso_after_seconds,
    tells_nothing_new,
)
from trusted_router.storage_wallet_challenges import (
    WALLET_CHALLENGE_SCOPE_KIND,
    normalize_wallet_address,
    parse_siwe_challenge_scope,
    reusable_wallet_challenge_nonce,
    wallet_challenge_nonce_is_valid,
    wallet_challenge_scope_id,
)
from trusted_router.synthetic.rollups import (
    RAW_SYNTHETIC_RETENTION_DAYS,
    ROLLUP_RETENTION_MONTHS,
    apply_sample_to_rollup,
    compact_rollup,
    new_rollup_for_sample,
    sample_rollup_ids,
)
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
from trusted_router.trust_tiers import (
    adverse_event_latches,
    adverse_event_payload,
    adverse_restamp_wins,
    adverse_transition_outcome,
    compute_trust_tier,
    payment_or_grant_event,
    payment_recovery_target,
    validate_adverse_event,
)
from trusted_router.types import IdentityVerificationStatus, UsageType

T = TypeVar("T")

log = logging.getLogger(__name__)

_AWS_DSQL_IAM_AUTH = "aws-dsql"

# When the network drops a connection without closing it, Linux keeps
# resending for about 15 minutes before the caller hears of it. On December 19,
# 2026 that held Azure's monitor loop, and its status page, for that long.
# tcp_user_timeout bounds sent data the server never acknowledges; keepalives
# bound a wait for a reply on a connection with nothing left to send. Neither
# limits a slow query: the server's kernel answers while the query runs. These
# are client socket options, so Aurora DSQL never sees them.
_DEAD_CONNECTION_KWARGS = {
    "keepalives": 1,
    "keepalives_idle": 10,
    "keepalives_interval": 5,
    "keepalives_count": 3,
    "tcp_user_timeout": 25_000,  # milliseconds; the keepalives take 25 s too
}

# SQLSTATEs meaning "the server rolled your transaction back whole; replaying
# it is the correct response". _run_transaction retries exactly these.
#
# Keyed on the SQLSTATE string rather than on a psycopg exception class, and
# that is the entire point. psycopg generates ONE FLAT CLASS PER SQLSTATE, each
# deriving straight from its DB-API base, so `SerializationFailure` (40001) and
# `DeadlockDetected` (40P01) are SIBLINGS of `TransactionRollback` (40000), not
# subclasses of it. `except psycopg.errors.TransactionRollback` therefore
# caught only a bare 40000 -- which no server in this fleet emits -- and every
# real abort fell through to the generic handler as a caller-visible
# StoreUnavailable. That is how a routine concurrent reserve came back as
# "Postgres could not service the storage operation" instead of retrying and
# reporting "insufficient credits" (CI run 31996299784). SQLSTATE is the
# DATABASE's contract; psycopg's class layout is not.
#
# The other two class-40 codes are deliberately absent:
#   40002 transaction_integrity_constraint_violation -- deterministic, so a
#         replay fails identically forever.
#   40003 statement_completion_unknown -- the statement may in fact have
#         COMMITTED, so replaying it could double-apply money.
_RETRYABLE_ROLLBACK_SQLSTATES = frozenset(
    {
        "40000",  # transaction_rollback
        "40001",  # serialization_failure -- Spanner ABORTED, DSQL OCC abort
        "40P01",  # deadlock_detected -- ordinary Postgres lock ordering
    }
)

_PGADAPTER_INTERNAL_INDEX_ERROR = re.compile(
    r"^Index \d+ out of bounds for length \d+$"
)


def _is_retryable_pgadapter_internal_error(exc: psycopg.Error) -> bool:
    """Recognize the PGAdapter analyzer failure that aborts a transaction.

    PGAdapter occasionally surfaces this Java bounds error as SQLSTATE P0001
    while resolving parameter types. The statement is rejected and psycopg's
    transaction context rolls the whole transaction back, so replaying on a
    fresh connection has the same safety property as a serialization retry.
    Keep this message match exact: arbitrary user-raised P0001 errors are not
    evidence that replay is safe.
    """

    return isinstance(exc, psycopg.errors.RaiseException) and bool(
        _PGADAPTER_INTERNAL_INDEX_ERROR.fullmatch(str(exc))
    )


#: Hard cap on the /status.json outbox-lag read, applied to BOTH the pool wait
#: and the statement. Matches `readiness_check`'s 3s, and for the same reason:
#: a public page must degrade rather than wait. It is far above the read's real
#: cost -- an index seek on tr_operational_analytics_outbox_enqueued_at_idx --
#: so hitting it means the database is not answering, which is exactly the
#: state that should publish `unreachable` instead of hanging the event loop.
OUTBOX_FRESHNESS_TIMEOUT_SECONDS = 3.0


def _int8_param(value: int | None) -> Int8 | None:
    """Bind a BIGINT value with the wire width PGAdapter expects.

    Psycopg normally chooses the smallest integer type that can hold a Python
    ``int``. PostgreSQL widens that value for a BIGINT column, but PGAdapter's
    INT64 parser rejects the resulting two-byte binary payload for values such
    as 1_000. The explicit Int8 wrapper is portable to PostgreSQL and keeps the
    Spanner PostgreSQL-dialect bind eight bytes wide.
    """

    return None if value is None else Int8(value)


_TIMESTAMPTZ_OID = psycopg.postgres.types["timestamptz"].oid


def _default_timestamptz_loader(fmt: pq.Format) -> type[PsycopgLoader]:
    loader = psycopg.adapters.get_loader(_TIMESTAMPTZ_OID, fmt)
    if loader is None:
        raise RuntimeError(f"psycopg has no timestamptz loader for format {fmt!r}")
    return loader


class _UtcTimestamptzLoader(Loader):
    """Delegate TIMESTAMPTZ parsing to psycopg and convert the result to UTC.

    psycopg decodes TIMESTAMPTZ in the session's time zone, which changes string
    formatting and breaks Python datetime comparison, hashing, and arithmetic
    across DST transitions because aware datetimes sharing one ZoneInfo compare
    by wall clock and ignore fold. Converting client-side avoids issuing
    ``SET TIME ZONE`` (backends such as Aurora DSQL reject session GUCs and this
    store also runs through PGAdapter). Connections already in UTC skip
    registration so psycopg's default C loaders run untouched.
    """

    _inner_cls: ClassVar[type[PsycopgLoader]]

    def __init__(self, oid: int, context: AdaptContext | None = None) -> None:
        super().__init__(oid, context)
        self._inner = self._inner_cls(oid, context)

    def load(self, data: Buffer) -> dt.datetime:
        value = cast(dt.datetime, self._inner.load(data))
        return value.astimezone(dt.UTC)


class _UtcTimestamptzTextLoader(_UtcTimestamptzLoader):
    format = pq.Format.TEXT
    _inner_cls = _default_timestamptz_loader(pq.Format.TEXT)


class _UtcTimestamptzBinaryLoader(_UtcTimestamptzLoader):
    format = pq.Format.BINARY
    _inner_cls = _default_timestamptz_loader(pq.Format.BINARY)


def _configure_utc_timestamptz(conn: psycopg.Connection[Any]) -> None:
    """Register UTC TIMESTAMPTZ loaders when the session is not already UTC."""
    if conn.info.timezone is dt.UTC:
        return
    conn.adapters.register_loader(_TIMESTAMPTZ_OID, _UtcTimestamptzTextLoader)
    conn.adapters.register_loader(_TIMESTAMPTZ_OID, _UtcTimestamptzBinaryLoader)


class _IamTokenConnectionPool(ConnectionPool):
    """Connection pool that obtains a new password for every connection.

    ``psycopg_pool`` resolves ``self.kwargs`` immediately before opening each
    physical connection. Updating the password here therefore covers initial
    fill, growth, idle replacement, and reconnects without reaching into
    psycopg internals.
    """

    def __init__(
        self,
        *args: Any,
        token_provider: Callable[[], str],
        **kwargs: Any,
    ) -> None:
        self._token_provider = token_provider
        connection_kwargs = kwargs.get("kwargs")
        if connection_kwargs is None:
            kwargs["kwargs"] = {}
        elif not isinstance(connection_kwargs, dict):
            raise TypeError("IAM token pool requires static connection kwargs")
        else:
            kwargs["kwargs"] = dict(connection_kwargs)
        super().__init__(*args, **kwargs)

    def _connect(self, timeout: float | None = None) -> Any:
        if not isinstance(self.kwargs, dict):  # Defensive: fixed in __init__.
            raise TypeError("IAM token pool requires mutable connection kwargs")
        self.kwargs["password"] = self._token_provider()
        return super()._connect(timeout)


def _aws_dsql_connection_details(
    dsn: str,
    *,
    region_override: str = "",
) -> tuple[str, str]:
    # Thin alias kept for callers/tests; the parser itself is shared with the
    # ClickHouse drain so the two cannot disagree about what a DSN means.
    return aws_dsql_connection_details(dsn, region_override=region_override)


def _aws_dsql_token_provider(
    hostname: str,
    region: str,
    *,
    admin: bool = True,
) -> Callable[[], str]:
    # Infrastructure SDK imports stay inside the selected adapter path so
    # ordinary Postgres deployments do not import or initialize boto3.
    import boto3

    client = boto3.client("dsql", region_name=region)
    # DSQL mints a token per role. The control plane IS the system of record and
    # connects as `admin`; anything connecting as a lesser role (the analytics
    # drain) must get the non-admin token or authentication fails.
    mint = (
        client.generate_db_connect_admin_auth_token
        if admin
        else client.generate_db_connect_auth_token
    )

    def generate_token() -> str:
        return cast(
            str,
            mint(
                Hostname=hostname,
                Region=region,
                ExpiresIn=900,
            ),
        )

    return generate_token


_GATEWAY_AUTHORIZATION_KIND = "gateway_authorization"
_GATEWAY_IDEMPOTENCY_KIND = "gateway_authorization_idempotency"
_GATEWAY_FINALIZATION_KIND = "gateway_authorization_finalization"
#: GatewayAuthorization.settlement value meaning "this spend is debt owed to
#: the home plane's ledger", not a debit against this plane's balance.
_DEFERRED_HOME_SETTLEMENT = "deferred_home"
_RESERVATION_KIND = "reservation"
_RESERVATION_IDEMPOTENCY_KIND = "reservation_idempotency"
_RESERVATION_IDEMPOTENCY_SCOPED_KIND = "reservation_idempotency_scoped"
_RESERVATION_FINALIZATION_KIND = "reservation_finalization"
# Cross-plane credit transfer (see trusted_router.credit_transfer).
_CREDIT_TRANSFER_KIND = "credit_transfer"
# Bounded recovery queue: written at escrow, DELETED at resolution, so the
# "which transfers are still unresolved?" scan is a PK-prefix range that
# shrinks to empty in steady state. Same reasoning as the analytics outbox,
# which deletes what it has delivered rather than advancing a cursor over a
# table that grows forever.
_CREDIT_TRANSFER_OPEN_KIND = "credit_transfer_open"
# DESTINATION side. Insert-once; the row IS the verdict and is never rewritten.
_CREDIT_TRANSFER_CLAIM_KIND = "credit_transfer_claim"
# SOURCE side. Insert-once; the row IS the authority to apply a verdict's
# balance change, exactly once. Without it the refund on RETURNED is decided by
# a read-then-write over the transfer row, and two callers that both read
# ESCROWED (an operator cancel racing the recovery pass) both refund — the one
# transition in this design that was not guarded by an insert-once row, and the
# only place the module's own conservation claim was false.
_CREDIT_TRANSFER_RESOLUTION_KIND = "credit_transfer_resolution"

_SESSION_AUTH_CONTEXT_SQL = """
    /* auth_session_context */
    WITH resolved_session AS (
      SELECT
        session_record.body AS session_body,
        session_record.body ->> 'user_id' AS user_id
      FROM tr_entities AS lookup_record
      JOIN tr_entities AS session_record
        ON session_record.kind = 'auth_session'
       AND session_record.id = lookup_record.body ->> 'session_id'
      WHERE lookup_record.kind = 'auth_session_lookup'
        AND lookup_record.id = %s
    )
    SELECT
      resolved.session_body,
      user_record.body,
      workspace_record.body,
      member_record.body
    FROM resolved_session AS resolved
    LEFT JOIN tr_entities AS user_record
      ON user_record.kind = 'user' AND user_record.id = resolved.user_id
    LEFT JOIN tr_entities AS member_record
      ON member_record.kind = 'member'
     AND member_record.body ->> 'user_id' = resolved.user_id
     AND member_record.id = ((member_record.body ->> 'workspace_id') || '#' || resolved.user_id)
    LEFT JOIN tr_entities AS workspace_record
      ON workspace_record.kind = 'workspace'
     AND workspace_record.id = member_record.body ->> 'workspace_id'
    ORDER BY member_record.id
"""

_API_KEY_AUTH_CONTEXT_SQL = """
    /* api_key_auth_context */
    SELECT key_record.body, workspace_record.body, creator_record.body
    FROM tr_entities AS lookup_record
    JOIN tr_entities AS key_record
      ON key_record.kind = 'api_key'
     AND key_record.id = lookup_record.body ->> 'key_id'
    LEFT JOIN tr_entities AS workspace_record
      ON workspace_record.kind = 'workspace'
     AND workspace_record.id = key_record.body ->> 'workspace_id'
    LEFT JOIN tr_entities AS creator_record
      ON creator_record.kind = 'user'
     AND creator_record.id = key_record.body ->> 'creator_user_id'
    WHERE lookup_record.kind = 'api_key_lookup'
      AND lookup_record.id = %s
"""

# One user's indexed chat-browser keys with their usage rows: a key-range read
# of that user's index rows, point lookups of those keys, and their
# tr_key_limit rows. Nothing else in the workspace is read. The index id range
# is a primary-key seek under any database collation, and exact, because
# every id of this kind is a fixed-width hex digest plus a suffix; see
# chat_browser_key_index_prefix. Rows are also checked against the key
# records' owner below.
_CHAT_BROWSER_KEYS_SQL = (
    "/* chat_browser_keys */ "
    "SELECT key_record.body, key_limit.shard, key_limit.usage, key_limit.byok_usage, "
    "key_limit.reserved, key_limit.day_usage, key_limit.day_start, key_limit.week_usage, "
    "key_limit.week_start, key_limit.month_usage, key_limit.month_start "
    "FROM tr_entities AS key_index "
    "JOIN tr_entities AS key_record "
    "ON key_record.kind = 'api_key' "
    "AND key_record.id = key_index.body ->> 'key_id' "
    "AND key_record.body ->> 'hash' = key_record.id "
    "LEFT JOIN tr_key_limit AS key_limit "
    "ON key_limit.workspace_id = %s "
    "AND key_limit.key_hash = key_record.id "
    "AND key_limit.shard >= 0 "
    "AND key_limit.shard < COALESCE(CAST(key_record.body ->> 'usage_shard_count' AS BIGINT), 1) "
    "WHERE key_index.kind = %s AND key_index.id >= %s AND key_index.id < %s "
    "ORDER BY key_record.id, key_limit.shard"
)

# The same key range alone, for the index's hashes and expiries.
_CHAT_BROWSER_KEY_INDEX_SQL = (
    "SELECT id, body ->> 'key_id', body ->> 'expires_at' FROM tr_entities "
    "WHERE kind = %s AND id >= %s AND id < %s ORDER BY id"
)

_CONSOLE_API_KEYS_SQL = """
    /* console_api_keys */
    WITH key_page AS (
      SELECT key_record.id, key_record.body
      FROM tr_entities AS key_index
      JOIN tr_entities AS key_record
        ON key_record.kind = 'api_key'
       AND key_record.id = key_index.body ->> 'key_id'
       AND key_record.body ->> 'hash' = key_record.id
      WHERE key_index.kind = 'api_key_by_workspace'
        AND key_index.id = (%s || '#' || key_record.id)
        AND key_record.body ->> 'workspace_id' = %s
        AND (%s OR COALESCE(key_record.body ->> 'disabled', 'false') != 'true')
      ORDER BY key_record.body ->> 'created_at' DESC, key_record.id
      LIMIT %s OFFSET %s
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
      ON key_limit.workspace_id = %s
     AND key_limit.key_hash = key_record.id
     AND key_limit.shard >= 0
     AND key_limit.shard < COALESCE(
       CAST(key_record.body ->> 'usage_shard_count' AS BIGINT),
       1
     )
    ORDER BY key_record.body ->> 'created_at' DESC,
             key_record.id,
             key_limit.shard
"""


def _split_sql_statements(schema: str) -> list[str]:
    """Split a schema file into statements, ignoring semicolons in comments.

    Splitting the raw text on ';' looks fine until a `--` comment contains one,
    at which point the comment's tail is handed to the server as a statement and
    fails with a syntax error naming a random English word. That is a genuinely
    confusing way to discover you cannot write prose in your own schema file, so
    strip line comments first.

    Deliberately not a full SQL parser: this file is ours, it has no dollar-quoted
    bodies or string literals containing semicolons, and DSQL forbids the stored
    procedures that would introduce them.
    """
    without_comments = "\n".join(line.split("--", 1)[0] for line in schema.splitlines())
    return [stmt.strip() for stmt in without_comments.split(";") if stmt.strip()]


_DSQL_RECEIPT_KEY_VERSIONS_INDEX = (
    "CREATE INDEX ASYNC IF NOT EXISTS tr_receipt_key_versions\n"
    "    ON tr_entities (kid, att_sha256)"
)


@lru_cache(maxsize=1)
def _schema_unique_index_wait_seconds() -> int:
    """Read the DSQL unique-index wait budget once, on first use."""
    value = os.environ.get("TR_SCHEMA_UNIQUE_INDEX_WAIT_SECONDS", "60")
    if not value.isascii() or not value.isdecimal() or int(value) < 1:
        raise ValueError("TR_SCHEMA_UNIQUE_INDEX_WAIT_SECONDS must be a positive integer")
    return int(value)


def _video_due_id(job: VideoJob) -> str:
    """Ordering key for the video due-index: `<next_poll_at>#<job_id>`.

    Lexicographic order over this string is chronological order over
    next_poll_at (ISO-8601, fixed width, Z-suffixed), which is what lets
    `ORDER BY id LIMIT n` in claim_video_jobs walk the queue in due order and
    stop at the first entry that is not yet due.  Matches
    storage_gcp_video_jobs._due_id; the two indexes never share a database, so
    they only have to be internally consistent.
    """
    return f"{job.next_poll_at}#{job.id}"


#: Statement bound for the best-effort starter-session gate (services/starter_session_gate.py).
STARTER_SESSION_STATEMENT_MS = 500


# How many times an add inserts a member row that a concurrent removal keeps
# taking away before it gives up (PostgresStore._add_member_tx).
_MEMBER_INSERT_ATTEMPTS = 3


class PostgresStore(OperationalAnalyticsReads):
    """Psycopg-backed Store implementation for the first portability increment."""

    entity_table = "tr_entities"

    def __init__(
        self,
        dsn: str,
        *,
        pool_min_size: int = 0,
        pool_max_size: int = 4,
        transaction_attempts: int = 8,
        postgres_iam_auth: str = "",
        postgres_iam_region: str = "",
        operational_analytics_outbox_enabled: bool = False,
        record_read_backend: str = "postgres",
        operational_analytics_clickhouse_url: str = "",
        operational_analytics_clickhouse_user: str = "tr_control_read",
        operational_analytics_clickhouse_password: str = "",
        operational_analytics_clickhouse_database: str = "tr",
        trust_settings: Any = None,
        max_workspaces_per_owner: int = 25,
        trust_qualifying_providers: frozenset[str] = frozenset({"stripe", "x402"}),
        trust_tier3_min_days: int = 30,
        trust_tier3_min_paid_microdollars: int = 50_000_000,
    ) -> None:
        if not dsn:
            raise ValueError("Postgres DSN is required")
        if transaction_attempts < 1:
            raise ValueError("transaction_attempts must be positive")
        self._transaction_attempts = transaction_attempts
        from trusted_router.storage_design_jobs import postgres_design_jobs

        self.design_jobs = postgres_design_jobs(self)
        self._record_read_backend = record_read_backend
        self._operational_analytics = (
            create_operational_analytics_client(
                url=operational_analytics_clickhouse_url,
                user=operational_analytics_clickhouse_user,
                password=operational_analytics_clickhouse_password,
                database=operational_analytics_clickhouse_database,
            )
            if record_read_backend == "clickhouse"
            else None
        )
        self.trust_settings = trust_settings
        self.max_workspaces_per_owner = int(max_workspaces_per_owner)
        self.trust_qualifying_providers = trust_qualifying_providers
        self.trust_tier3_min_days = int(trust_tier3_min_days)
        self.trust_tier3_min_paid_microdollars = int(
            trust_tier3_min_paid_microdollars
        )
        # Aurora DSQL refuses the GUC outright -- `SET LOCAL statement_timeout`
        # answers `ERROR: setting configuration parameter "statement_timeout"
        # not supported` -- so issuing it does not merely fail to bound the
        # query, it raises and takes the whole read with it. That is how the
        # AWS-EU control plane published
        # `analytics: {available: false, reason: "unreachable"}` for an outbox
        # it could in fact read: the timeout added to make the read safe was
        # the only reason it failed. What still bounds these reads on DSQL is
        # the pool-acquire timeout below and, for the status page, the
        # caller-side wait in routes/public.py.
        self._supports_statement_timeout = postgres_iam_auth != _AWS_DSQL_IAM_AUTH
        if not postgres_iam_auth:
            self._pool = ConnectionPool(
                conninfo=dsn,
                kwargs=dict(_DEAD_CONNECTION_KWARGS),
                min_size=pool_min_size,
                max_size=pool_max_size,
                open=True,
                configure=_configure_utc_timestamptz,
            )
        elif postgres_iam_auth == _AWS_DSQL_IAM_AUTH:
            hostname, region = _aws_dsql_connection_details(
                dsn,
                region_override=postgres_iam_region,
            )
            self._pool = _IamTokenConnectionPool(
                conninfo=dsn,
                token_provider=_aws_dsql_token_provider(
                    hostname,
                    region,
                    admin=dsql_token_is_admin(dsn),
                ),
                kwargs=dict(_DEAD_CONNECTION_KWARGS),
                min_size=pool_min_size,
                max_size=pool_max_size,
                open=True,
                configure=_configure_utc_timestamptz,
            )
        else:
            raise ValueError(
                "Unsupported TR_POSTGRES_IAM_AUTH value "
                f"{postgres_iam_auth!r}; expected 'aws-dsql' or empty"
            )
        # Durable ClickHouse hand-off for tenant activity and synthetic status.
        # Off by default and gated on the same config flag as the Spanner path
        # (`operational_analytics_outbox_enabled`), so enabling delivery is one
        # decision made in one place rather than per-cloud.
        self._operational_analytics_outbox = (
            PostgresOperationalAnalyticsOutbox(self._run_transaction)
            if operational_analytics_outbox_enabled
            else None
        )
        self.bedrock_group_buy_store = PostgresBedrockGroupBuy(
            run_transaction=self._run_transaction,
            read_entity_tx=self._read_entity_tx,
            write_entity_tx=self._write_entity_tx,
            delete_entity_tx=self._delete_entity_tx,
            read_entity=self._read_entity,
            list_entities=self._list_entities,
        )

    def close(self) -> None:
        """Close the connection pool."""
        self._pool.close()

    def _bound_statement(self, conn: Any, seconds: float) -> None:
        """Cap one statement server-side where the backend allows it.

        Silent on DSQL by design, not by accident: see
        `_supports_statement_timeout`. Callers must still hold their own bound
        (a pool-acquire timeout, and a caller-side wait for anything on a
        request path), because on DSQL this call does nothing.
        """
        if self._supports_statement_timeout:
            conn.execute(f"SET LOCAL statement_timeout = '{seconds:g}s'")

    def readiness_check(self) -> None:
        """Verify the billing database without permitting an unbounded wait."""

        with self._pool.connection(timeout=3.0) as conn:
            with conn.transaction():
                self._bound_statement(conn, 3.0)
                conn.execute("SELECT 1 FROM tr_credit_balance LIMIT 1").fetchone()

    def apply_schema(self) -> None:
        """Apply the package-owned schema idempotently.

        DDL runs statement-by-statement in **autocommit**, not inside a
        transaction. Stock Postgres has transactional DDL and would accept
        either, but Spanner's PostgreSQL dialect rejects DDL inside an explicit
        transaction outright ("DDL statements are only allowed outside explicit
        transactions"). Doing it the portable way costs nothing here and is the
        difference between this backend running on all three clouds or only on
        the one it was written against.

        The consequence to know: schema application is therefore NOT atomic.
        A failure part-way leaves earlier statements applied. Every statement is
        `IF NOT EXISTS`, so re-running converges rather than conflicting.
        """
        schema = Path(__file__).with_name("storage_postgres_schema.sql").read_text()
        statements = _split_sql_statements(schema)

        with self._pool.connection() as conn:
            previous_autocommit = conn.autocommit
            conn.autocommit = True
            try:
                for statement in statements:
                    self._execute_ddl(conn, statement)
            finally:
                conn.autocommit = previous_autocommit

    @staticmethod
    def _execute_ddl(conn: Any, statement: str) -> None:
        """Run one DDL statement, tolerating Aurora DSQL's async-index rule.

        DSQL builds indexes asynchronously and rejects a plain `CREATE INDEX`
        with "unsupported mode. please use CREATE INDEX ASYNC." Stock Postgres
        and Spanner's PG dialect both reject the `ASYNC` keyword, so neither
        spelling is portable on its own.

        Rather than branch on a configured dialect — which would mean the DSN
        has to declare what it is, and would be wrong the first time someone
        pointed it somewhere new — try the portable form and fall back only on
        the specific error DSQL raises. The backend then adapts to whatever it
        is actually connected to.

        DSQL's ASYNC build returns immediately and completes in the background.
        Read indexes serve correct (just slower) queries while building.
        An ASYNC unique index enforces uniqueness once its background build
        completes (seconds on these small tables).
        """
        try:
            conn.execute(statement, prepare=False)
            return
        except psycopg.errors.FeatureNotSupported:
            index_head = re.match(
                r"\s*CREATE\s+(?P<unique>UNIQUE\s+)?INDEX\b", statement, re.IGNORECASE,
            )
            if index_head is None or re.match(
                r"\s*ASYNC\b", statement[index_head.end():], re.IGNORECASE,
            ):
                raise
        if statement.lstrip().startswith(
            "CREATE INDEX IF NOT EXISTS tr_receipt_key_versions"
        ):
            # DSQL has no partial indexes. The same runtime signal that requires
            # ASYNC also selects its plain nullable-column index; the public
            # query still excludes NULL rows on every dialect.
            async_statement = _DSQL_RECEIPT_KEY_VERSIONS_INDEX
        else:
            async_statement = statement[:index_head.end()] + " ASYNC" + statement[index_head.end():]
        conn.execute(async_statement, prepare=False)
        if index_head.group("unique"):
            name_match = re.match(
                r'\s*(?:IF\s+NOT\s+EXISTS\s+)?("(?:[^"]|"")+"|\S+)',
                statement[index_head.end():], re.IGNORECASE,
            )
            assert name_match is not None  # The server accepted the index DDL.
            name = name_match[1]
            name = name[1:-1].replace('""', '"') if name.startswith('"') else name.lower()
            wait_seconds = _schema_unique_index_wait_seconds()
            warned = False
            for attempt in range(wait_seconds + 1):
                try:
                    row = conn.execute(
                        "SELECT i.indisvalid FROM pg_index i "
                        "JOIN pg_class c ON c.oid = i.indexrelid "
                        "JOIN pg_namespace n ON n.oid = c.relnamespace "
                        "WHERE c.relname = %s AND n.nspname = current_schema()",
                        (name,), prepare=False,
                    ).fetchone()
                    if row and row[0]:
                        return
                except psycopg.Error:
                    if not warned:
                        log.warning("Could not read validity of DSQL unique index %s; retrying", name)
                        warned = True
                if attempt < wait_seconds:
                    time.sleep(1)
            # Without a valid arbiter, dependent writes fail closed: no insert,
            # no duplicate; the provider redelivers. Raising here would instead
            # crash-loop the whole control plane over one dedup index.
            log.error(
                "DSQL unique index %s is not valid; writes depending on it will be refused "
                "until it is valid. Check SELECT * FROM sys.jobs; drop and recreate a failed build.",
                name,
            )

    # Generic entity IO ------------------------------------------------------

    def _run_transaction(self, operation: Callable[[Any], T]) -> T:
        last_retryable_error: BaseException | None = None
        for _attempt in range(self._transaction_attempts):
            try:
                with self._pool.connection() as conn:
                    with conn.transaction():
                        return operation(conn)
            except psycopg.Error as exc:
                # Retry on SQLSTATE, NOT on psycopg's exception classes. See
                # _RETRYABLE_ROLLBACK_SQLSTATES: psycopg gives every SQLSTATE
                # its own flat class, so the obvious `except TransactionRollback`
                # silently caught neither 40001 nor 40P01.
                #
                # Safe to retry because the transaction rolled back whole: an
                # idempotency row inserted on the failed attempt is gone, so
                # the retry re-inserts and credits exactly once.
                if (
                    exc.sqlstate in _RETRYABLE_ROLLBACK_SQLSTATES
                    or _is_retryable_pgadapter_internal_error(exc)
                ):
                    last_retryable_error = exc
                    continue
                if isinstance(exc, psycopg.IntegrityError):
                    raise StoreConflict("Postgres write conflict") from exc
                raise StoreUnavailable("Postgres could not service the storage operation") from exc
        raise StoreConflict(
            "Postgres transaction repeatedly rolled back after a retryable database error"
        ) from last_retryable_error

    def _read_entity_tx(
        self,
        conn: Any,
        kind: str,
        entity_id: str,
        cls: type[T],
        *,
        for_update: bool = False,
    ) -> T | None:
        query = "SELECT body FROM tr_entities WHERE kind = %s AND id = %s"
        if for_update:
            query += " FOR UPDATE"
        row = conn.execute(query, (kind, entity_id)).fetchone()
        if row is None:
            return None
        raw = row[0]
        data = json.loads(raw) if isinstance(raw, str) else dict(raw)
        if cls is dict:
            return cast(T, data)
        if dataclasses.is_dataclass(cls):
            known = {field.name for field in dataclasses.fields(cls)}
            data = {key: value for key, value in data.items() if key in known}
        return cls(**data)

    def _read_entity(self, kind: str, entity_id: str, cls: type[T]) -> T | None:
        return self._run_transaction(lambda conn: self._read_entity_tx(conn, kind, entity_id, cls))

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

        def operation(conn: Any) -> ReceiptKeyWriteOutcome:
            legacy = self._read_entity_tx(
                conn,
                RECEIPT_KEY_KIND,
                validated.kid,
                ReceiptKey,
                for_update=True,
            )
            if legacy is not None:
                legacy = with_receipt_attestation_sha256(legacy)
                legacy_id = receipt_key_entity_id(legacy.kid, legacy.att_sha256)
                self._write_receipt_key_tx(conn, legacy_id, legacy)
                self._delete_entity_tx(conn, RECEIPT_KEY_KIND, validated.kid)
            existing = self._read_entity_tx(
                conn,
                RECEIPT_KEY_KIND,
                entity_id,
                ReceiptKey,
                for_update=True,
            )
            candidate, outcome = merge_receipt_key_observation(
                existing,
                validated,
                refresh_last_seen=refresh_last_seen,
            )
            if candidate is None or outcome in {"conflict", "invalid"}:
                return outcome
            if existing is None:
                if self._insert_receipt_key_once_tx(conn, entity_id, candidate):
                    return "appended"
                # A concurrent transaction inserted this document after our absent
                # read. Lock its now-committed verdict before comparing.
                existing = self._read_entity_tx(
                    conn,
                    RECEIPT_KEY_KIND,
                    entity_id,
                    ReceiptKey,
                    for_update=True,
                )
                if existing is None:  # pragma: no cover - database invariant
                    raise StoreConflict("receipt key insert conflict lost its row")
                candidate, outcome = merge_receipt_key_observation(
                    existing,
                    validated,
                    refresh_last_seen=refresh_last_seen,
                )
            if candidate is not None and outcome == "refreshed":
                self._write_receipt_key_tx(conn, entity_id, candidate)
            return outcome

        return self._run_transaction(operation)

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

        def operation(conn: Any) -> list[ReceiptKey]:
            after_pair = after or ("", "")
            params: tuple[Any, ...]
            if phase == "v":
                query = (
                    "SELECT body FROM tr_entities WHERE kid IS NOT NULL "
                    "AND att_sha256 IS NOT NULL AND kind = %s "
                    "AND (kid > %s OR (kid = %s AND att_sha256 > %s)) "
                    "ORDER BY kid, att_sha256 LIMIT %s"
                )
                params = (RECEIPT_KEY_KIND, after_pair[0], after_pair[0], after_pair[1], bounded)
            elif phase == "l":
                query = (
                    "SELECT body FROM tr_entities WHERE kind = %s "
                    "AND (kid IS NULL OR att_sha256 IS NULL) AND id > %s "
                    "ORDER BY id LIMIT %s"
                )
                params = (RECEIPT_KEY_KIND, legacy_after or "", bounded)
            elif phase is not None:
                raise ValueError(f"unknown receipt-key pagination phase: {phase!r}")
            elif kid is None:
                query = (
                    "WITH versioned AS (SELECT body FROM tr_entities "
                    "WHERE kid IS NOT NULL AND att_sha256 IS NOT NULL AND kind = %s "
                    "AND (kid > %s OR (kid = %s AND att_sha256 > %s)) "
                    "ORDER BY kid, att_sha256 LIMIT %s), "
                    "legacy AS (SELECT body FROM tr_entities WHERE kind = %s "
                    "AND (kid IS NULL OR att_sha256 IS NULL) AND id >= %s "
                    "ORDER BY id LIMIT %s) "
                    "SELECT body FROM versioned UNION ALL SELECT body FROM legacy"
                )
                params = (
                    RECEIPT_KEY_KIND,
                    after_pair[0],
                    after_pair[0],
                    after_pair[1],
                    bounded,
                    RECEIPT_KEY_KIND,
                    after_pair[0],
                    bounded,
                )
            else:
                query = (
                    "WITH versioned AS (SELECT body FROM tr_entities "
                    "WHERE kid = %s AND kid IS NOT NULL "
                    "AND att_sha256 IS NOT NULL AND kind = %s "
                    "AND (kid > %s OR (kid = %s AND att_sha256 > %s)) "
                    "ORDER BY kid, att_sha256 LIMIT %s), "
                    "legacy AS (SELECT body FROM tr_entities WHERE kind = %s AND id = %s "
                    "AND (kid IS NULL OR att_sha256 IS NULL) LIMIT %s) "
                    "SELECT body FROM versioned UNION ALL SELECT body FROM legacy"
                )
                params = (
                    kid,
                    RECEIPT_KEY_KIND,
                    after_pair[0],
                    after_pair[0],
                    after_pair[1],
                    bounded,
                    RECEIPT_KEY_KIND,
                    kid,
                    bounded,
                )
            result: list[ReceiptKey] = []
            known = {field.name for field in dataclasses.fields(ReceiptKey)}
            for (raw,) in conn.execute(query, params).fetchall():
                data = json.loads(raw) if isinstance(raw, str) else dict(raw)
                result.append(
                    ReceiptKey(**{key: value for key, value in data.items() if key in known})
                )
            return result

        return ordered_receipt_key_page(
            self._run_transaction(operation),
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

        def operation(conn: Any) -> list[str]:
            rows = conn.execute(
                "SELECT id, body FROM tr_entities WHERE kind = %s AND id > %s "
                "AND (kid IS NULL OR att_sha256 IS NULL) ORDER BY id LIMIT %s FOR UPDATE",
                (RECEIPT_KEY_KIND, after or "", bounded),
            ).fetchall()
            known = {field.name for field in dataclasses.fields(ReceiptKey)}
            updated: list[str] = []
            for entity_id, raw in rows:
                data = json.loads(raw) if isinstance(raw, str) else dict(raw)
                record = with_receipt_attestation_sha256(
                    ReceiptKey(**{key: value for key, value in data.items() if key in known})
                )
                self._write_receipt_key_tx(conn, str(entity_id), record)
                updated.append(str(entity_id))
            return updated

        return self._run_transaction(operation)

    def _write_receipt_key_tx(
        self,
        conn: Any,
        entity_id: str,
        value: ReceiptKey,
    ) -> None:
        conn.execute(
            "INSERT INTO tr_entities (kind, id, body, kid, att_sha256, updated_at) "
            "VALUES (%s, %s, %s::jsonb, %s, %s, CURRENT_TIMESTAMP) "
            "ON CONFLICT (kind, id) DO UPDATE SET body = EXCLUDED.body, "
            "kid = EXCLUDED.kid, att_sha256 = EXCLUDED.att_sha256, "
            "updated_at = EXCLUDED.updated_at",
            (
                RECEIPT_KEY_KIND,
                entity_id,
                json_body(value),
                value.kid,
                value.att_sha256,
            ),
        )

    def _insert_receipt_key_once_tx(
        self,
        conn: Any,
        entity_id: str,
        value: ReceiptKey,
    ) -> bool:
        cursor = conn.execute(
            "INSERT INTO tr_entities (kind, id, body, kid, att_sha256, updated_at) "
            "VALUES (%s, %s, %s::jsonb, %s, %s, CURRENT_TIMESTAMP) "
            "ON CONFLICT (kind, id) DO NOTHING",
            (
                RECEIPT_KEY_KIND,
                entity_id,
                json_body(value),
                value.kid,
                value.att_sha256,
            ),
        )
        return cursor.rowcount == 1

    def observe_gateway_boot(self, record: GatewayBoot) -> GatewayBoot:
        def operation(conn: Any) -> GatewayBoot:
            existing = self._read_entity_tx(
                conn,
                GATEWAY_BOOT_KIND,
                record.kid,
                GatewayBoot,
                for_update=True,
            )
            if existing is None:
                # FOR UPDATE locks no absent row, so insert once first and
                # re-read the winning row under FOR UPDATE on conflict.
                if self._insert_entity_once_tx(conn, GATEWAY_BOOT_KIND, record.kid, record):
                    return record
                existing = self._read_entity_tx(
                    conn,
                    GATEWAY_BOOT_KIND,
                    record.kid,
                    GatewayBoot,
                    for_update=True,
                )
                if existing is None:
                    raise StoreConflict("gateway boot row missing after insert conflict")
            merged = merge_gateway_boot(existing, record)
            self._write_entity_tx(conn, GATEWAY_BOOT_KIND, record.kid, merged)
            return merged

        return self._run_transaction(operation)

    def get_gateway_boot(self, kid: str) -> GatewayBoot | None:
        return self._read_entity(GATEWAY_BOOT_KIND, kid, GatewayBoot)

    def _list_entities(
        self,
        kind: str,
        cls: type[T],
        *,
        limit: int | None = None,
    ) -> list[T]:
        def operation(conn: Any) -> list[T]:
            query = "SELECT body FROM tr_entities WHERE kind = %s ORDER BY id"
            params: tuple[Any, ...] = (kind,)
            if limit is not None:
                query += " LIMIT %s"
                params = (kind, max(0, limit))
            rows = conn.execute(query, params).fetchall()
            result: list[T] = []
            for row in rows:
                raw = row[0]
                data = json.loads(raw) if isinstance(raw, str) else dict(raw)
                if cls is dict:
                    result.append(cast(T, data))
                    continue
                if dataclasses.is_dataclass(cls):
                    known = {field.name for field in dataclasses.fields(cls)}
                    data = {key: value for key, value in data.items() if key in known}
                result.append(cls(**data))
            return result

        return self._run_transaction(operation)

    @staticmethod
    def _like_prefix(prefix: str) -> str:
        """Turn an id prefix into a LIKE pattern that cannot act as a wildcard.

        Secondary-index ids are `<owner>#<rest>`, and owner ids routinely
        contain `_`.  In LIKE, `_` matches ANY single character, so the
        natural-looking `id LIKE 'ws_abc#%'` also matches `wsXabc#...` — one
        tenant's prefix scan can return another tenant's rows.  Escaping is a
        correctness requirement here, not hygiene.
        """
        escaped = prefix.replace("\\", "\\\\").replace("%", r"\%").replace("_", r"\_")
        return f"{escaped}%"

    def _write_entity_tx(
        self,
        conn: Any,
        kind: str,
        entity_id: str,
        value: Any,
    ) -> None:
        conn.execute(
            "INSERT INTO tr_entities (kind, id, body, updated_at) "
            "VALUES (%s, %s, %s::jsonb, CURRENT_TIMESTAMP) "
            "ON CONFLICT (kind, id) DO UPDATE "
            "SET body = EXCLUDED.body, updated_at = EXCLUDED.updated_at",
            (kind, entity_id, json_body(value)),
        )

    def _delete_entity_tx(self, conn: Any, kind: str, entity_id: str) -> int:
        cursor = conn.execute(
            "DELETE FROM tr_entities WHERE kind = %s AND id = %s",
            (kind, entity_id),
        )
        return int(cursor.rowcount)

    def _insert_entity_once_tx(
        self,
        conn: Any,
        kind: str,
        entity_id: str,
        value: Any,
    ) -> bool:
        cursor = conn.execute(
            "INSERT INTO tr_entities (kind, id, body, updated_at) "
            "VALUES (%s, %s, %s::jsonb, CURRENT_TIMESTAMP) "
            "ON CONFLICT (kind, id) DO NOTHING",
            (kind, entity_id, json_body(value)),
        )
        return cursor.rowcount == 1

    def _write_indexed_entity_tx(
        self,
        conn: Any,
        kind: str,
        entity_id: str,
        value: Any,
        *,
        indexed_at: str,
        index_date: str | None = None,
        index_target: str | None = None,
        index_probe_type: str | None = None,
        index_monitor_region: str | None = None,
        index_period: str | None = None,
    ) -> None:
        conn.execute(
            "INSERT INTO tr_entities "
            "(kind, id, body, indexed_at, index_date, index_target, "
            "index_probe_type, index_monitor_region, index_period, updated_at) "
            "VALUES (%s, %s, %s::jsonb, %s, %s, %s, %s, %s, %s, "
            "CURRENT_TIMESTAMP) "
            "ON CONFLICT (kind, id) DO UPDATE SET "
            "body = EXCLUDED.body, "
            "indexed_at = EXCLUDED.indexed_at, "
            "index_date = EXCLUDED.index_date, "
            "index_target = EXCLUDED.index_target, "
            "index_probe_type = EXCLUDED.index_probe_type, "
            "index_monitor_region = EXCLUDED.index_monitor_region, "
            "index_period = EXCLUDED.index_period, "
            "updated_at = EXCLUDED.updated_at",
            (
                kind,
                entity_id,
                json_body(value),
                _parse_timestamp(indexed_at),
                index_date,
                index_target,
                index_probe_type,
                index_monitor_region,
                index_period,
            ),
        )

    def _insert_indexed_entity_once_tx(
        self,
        conn: Any,
        kind: str,
        entity_id: str,
        value: Any,
        *,
        indexed_at: str,
        index_period: str,
    ) -> bool:
        cursor = conn.execute(
            "INSERT INTO tr_entities "
            "(kind, id, body, indexed_at, index_period, updated_at) "
            "VALUES (%s, %s, %s::jsonb, %s, %s, CURRENT_TIMESTAMP) "
            "ON CONFLICT (kind, id) DO NOTHING",
            (
                kind,
                entity_id,
                json_body(value),
                _parse_timestamp(indexed_at),
                index_period,
            ),
        )
        return cursor.rowcount == 1

    def _owner_workspace_shards_tx(
        self, conn: Any, owner_user_id: str
    ) -> list[tuple[str, int]]:
        rows = conn.execute(
            "SELECT ow.workspace_id, COUNT(cb.shard) "
            "FROM tr_owner_workspace AS ow "
            "JOIN tr_credit_balance AS cb ON cb.workspace_id = ow.workspace_id "
            "WHERE ow.owner_user_id = %s GROUP BY ow.workspace_id "
            "ORDER BY ow.workspace_id",
            (owner_user_id,),
        ).fetchall()
        return [(str(workspace_id), int(shards)) for workspace_id, shards in rows]

    def _require_owner_growth_tx(
        self,
        conn: Any,
        owner_user_id: str,
        *,
        added_shards: int,
        enforce_count: bool,
    ) -> list[tuple[str, int]]:
        # The owner row serializes count-and-insert on ordinary PostgreSQL.
        # Aurora DSQL/PGAdapter may abort instead; _run_transaction retries it.
        owner = self._read_entity_tx(conn, "user", owner_user_id, User, for_update=True)
        if owner is not None and owner.disabled:
            raise ValueError("account_closed")
        owned = self._owner_workspace_shards_tx(conn, owner_user_id)
        if enforce_count and len(owned) >= self.max_workspaces_per_owner:
            raise WorkspaceOwnerLimitExceeded(
                "owner has reached TR_MAX_WORKSPACES_PER_OWNER"
            )
        require_owner_trust_budget([*([shards for _workspace, shards in owned]), added_shards])
        return owned

    def _insert_owner_inventory_tx(
        self, conn: Any, owner_user_id: str, workspace_id: str
    ) -> None:
        inserted = conn.execute(
            "INSERT INTO tr_owner_workspace (owner_user_id, workspace_id) "
            "VALUES (%s, %s) "
            "ON CONFLICT (owner_user_id, workspace_id) DO NOTHING",
            (owner_user_id, workspace_id),
        )
        if inserted.rowcount != 1:
            raise RuntimeError("new workspace owner inventory already exists")

    def _create_workspace_tx(
        self,
        conn: Any,
        owner_user_id: str,
        name: str,
        trial_credit_microdollars: int | None,
    ) -> Workspace:
        workspace = Workspace(
            id=str(uuid.uuid4()),
            name=name,
            owner_user_id=owner_user_id,
        )
        member = Member(
            workspace_id=workspace.id,
            user_id=owner_user_id,
            role="owner",
        )
        credit = CreditAccount(workspace_id=workspace.id)
        owned = self._require_owner_growth_tx(
            conn,
            owner_user_id,
            added_shards=credit_shard_count(credit),
            enforce_count=True,
        )
        initial_total = 0 if trial_credit_microdollars is None else int(trial_credit_microdollars)
        self._write_entity_tx(conn, "workspace", workspace.id, workspace)
        self._write_entity_tx(
            conn,
            "member",
            member_id(workspace.id, owner_user_id),
            member,
        )
        self._write_entity_tx(conn, "credit", workspace.id, credit)
        conn.execute(
            "INSERT INTO tr_credit_balance "
            "(workspace_id, shard, total_credits, source_updated_at, updated_at) "
            "VALUES (%s, 0, %s, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)",
            (workspace.id, initial_total),
        )
        self._insert_owner_inventory_tx(conn, owner_user_id, workspace.id)
        owner = self._read_entity_tx(
            conn, "user", owner_user_id, User, for_update=True
        )
        if owner is not None:
            owner.owner_workspace_count = len(owned) + 1
            self._write_entity_tx(conn, "user", owner.id, owner)
        if initial_total > 0:
            recorded_at = dt.datetime.now(dt.UTC)
            self._insert_credit_trust_event_tx(
                conn,
                workspace_id=workspace.id,
                event_id=f"provisioning:{workspace.id}",
                amount_microdollars=initial_total,
                provenance=CreditProvenance(
                    "provisioning", "system", None, recorded_at
                ),
                recorded_at=recorded_at,
            )
        return workspace

    def _consume_secret(
        self,
        *,
        raw_secret: str,
        lookup_kind: str,
        lookup_field: str,
        entity_kind: str,
        cls: type[T],
        expiry_field: str,
        purpose: str | None = None,
    ) -> T | None:
        lookup_hash = lookup_hash_api_key(raw_secret)

        def consume(conn: Any) -> T | None:
            lookup = self._read_entity_tx(
                conn,
                lookup_kind,
                lookup_hash,
                dict,
            )
            if lookup is None:
                return None
            record = self._read_entity_tx(
                conn,
                entity_kind,
                str(lookup[lookup_field]),
                cls,
                for_update=True,
            )
            if record is None or getattr(record, "consumed_at", None) is not None:
                return None
            if purpose is not None and getattr(record, "purpose", None) != purpose:
                return None
            if _is_expired(cast(str | None, getattr(record, expiry_field))):
                return None
            secret_record = cast(Any, record)
            if not verify_api_key(
                raw_secret,
                secret_record.salt,
                secret_record.secret_hash,
            ):
                return None
            secret_record.consumed_at = iso_now()
            self._write_entity_tx(
                conn,
                entity_kind,
                secret_record.hash,
                record,
            )
            return record

        return self._run_transaction(consume)

    @staticmethod
    def _expires_at(ttl_seconds: int) -> str:
        return (
            (utcnow() + dt.timedelta(seconds=max(ttl_seconds, 60)))
            .isoformat()
            .replace("+00:00", "Z")
        )

    @staticmethod
    def _not_implemented(method: str) -> Never:
        raise NotImplementedError(f"PostgresStore.{method} is not implemented in increment 1")

    # Lifecycle --------------------------------------------------------------

    def reset(self) -> None:
        self._not_implemented("reset")

    # Users + workspaces -----------------------------------------------------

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

        def operation(conn: Any) -> None:
            current = self._read_entity_tx(conn, ENTITY_KIND, "current", dict, for_update=True) or {}
            if current.get("revision") != expected_revision:
                raise StoreConflict("Company affiliation directory changed during import")
            # SELECT FOR UPDATE cannot lock an absent initial pointer.
            if not current and not self._insert_entity_once_tx(conn, ENTITY_KIND, "current", documents["current"]):
                raise StoreConflict("Company affiliation directory changed during import")
            for document_id, document in documents.items():
                self._write_entity_tx(conn, ENTITY_KIND, document_id, document)

        self._run_transaction(operation)
        self._company_affiliation_directory = None

    def get_social_reward_enrollment(self, user_id: str) -> SocialRewardEnrollment | None:
        return self._read_entity("social_reward_enrollment", user_id, SocialRewardEnrollment)

    def dismiss_social_rewards(self, user_id: str) -> bool:
        def txn(conn: Any) -> bool:
            record = self._read_entity_tx(
                conn, "social_reward_enrollment", user_id, SocialRewardEnrollment,
                for_update=True,
            )
            if record is None or record.dismissed:
                return False
            record.dismissed = True
            self._write_entity_tx(conn, "social_reward_enrollment", user_id, record)
            return True

        return self._run_transaction(txn)

    def mark_social_reward_first_call(self, user_id: str) -> bool:
        def txn(conn: Any) -> bool:
            record = self._read_entity_tx(
                conn, "social_reward_enrollment", user_id, SocialRewardEnrollment,
                for_update=True,
            )
            if record is None or record.first_call_complete:
                return False
            record.first_call_complete = True
            self._write_entity_tx(conn, "social_reward_enrollment", user_id, record)
            return True

        return self._run_transaction(txn)

    def has_credit_grant(self, workspace_id: str, event_id: str) -> bool:
        with self._pool.connection() as conn:
            row = conn.execute(
                "SELECT kind FROM tr_trust_event WHERE workspace_id=%s AND event_id=%s",
                (workspace_id, event_id),
            ).fetchone()
        return bool(row is not None and row[0] == "grant")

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
        normalized_email = normalize_email(email or user_id)

        def ensure(conn: Any) -> User:
            existing = self._read_entity_tx(
                conn,
                "email_user",
                normalized_email,
                dict,
                for_update=True,
            )
            if existing is not None:
                user = self._read_entity_tx(
                    conn,
                    "user",
                    str(existing["user_id"]),
                    User,
                )
                if user is not None:
                    return user

            trial_credit = trial_credit_microdollars
            rewards_issuer = social_rewards_issuer
            if credit_domain_limit is not None and trial_credit:
                domain = email_domain(normalized_email)
                # FOR UPDATE cannot lock an absent row under READ COMMITTED, so
                # create the counter first; concurrent first sign-ups on a domain
                # then queue on the same row lock instead of each reading "none".
                self._insert_entity_once_tx(
                    conn, SIGNUP_CREDIT_DOMAIN_KIND, domain, {"count": 0}
                )
                counter = self._read_entity_tx(
                    conn, SIGNUP_CREDIT_DOMAIN_KIND, domain, dict, for_update=True
                )
                granted = int(counter["count"]) if counter else 0
                if granted >= credit_domain_limit:
                    trial_credit = 0
                    rewards_issuer = None
                else:
                    self._write_entity_tx(
                        conn, SIGNUP_CREDIT_DOMAIN_KIND, domain, {"count": granted + 1}
                    )
            user = User(id=str(uuid.uuid4()), email=normalized_email, email_verified=email_verified)
            self._write_entity_tx(conn, "user", user.id, user)
            self._write_entity_tx(
                conn,
                "email_user",
                normalized_email,
                {"user_id": user.id},
            )
            workspace = self._create_workspace_tx(
                conn,
                user.id,
                "Personal Workspace",
                trial_credit,
            )
            if rewards_issuer is not None:
                self._write_entity_tx(
                    conn, "social_reward_enrollment", user.id,
                    SocialRewardEnrollment(user.id, workspace.id, rewards_issuer),
                )
            return user

        return self._run_transaction(ensure)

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

        def write(conn: Any) -> ProviderAccessGrant:
            if self._read_entity_tx(conn, "user", user_id, User) is None:
                raise ValueError("user does not exist")
            self._write_entity_tx(
                conn,
                "provider_access",
                f"{user_id}#{normalized_provider}",
                grant,
            )
            return grant

        return self._run_transaction(write)

    def list_provider_access_for_user(self, user_id: str) -> list[ProviderAccessGrant]:
        def read(conn: Any) -> list[ProviderAccessGrant]:
            rows = conn.execute(
                "SELECT body FROM tr_entities "
                "WHERE kind = 'provider_access' AND id LIKE %s "
                "ORDER BY id",
                (f"{user_id}#%",),
            ).fetchall()
            return [
                ProviderAccessGrant(
                    **(json.loads(row[0]) if isinstance(row[0], str) else dict(row[0]))
                )
                for row in rows
            ]

        return self._run_transaction(read)

    def list_provider_access_for_provider(self, provider: str) -> list[ProviderAccessGrant]:
        normalized_provider = normalize_provider_access_slug(provider)
        known = {field.name for field in dataclasses.fields(ProviderAccessGrant)}

        def read(conn: Any) -> list[ProviderAccessGrant]:
            rows = conn.execute(
                "SELECT body FROM tr_entities "
                "WHERE kind = 'provider_access' "
                "ORDER BY id",
            ).fetchall()
            grants: list[ProviderAccessGrant] = []
            for row in rows:
                data = json.loads(row[0]) if isinstance(row[0], str) else dict(row[0])
                grant = ProviderAccessGrant(
                    **{key: value for key, value in data.items() if key in known}
                )
                if grant.provider == normalized_provider:
                    grants.append(grant)
            grants.sort(key=lambda grant: grant.user_id)
            return grants

        return self._run_transaction(read)

    def revoke_provider_access(self, user_id: str, provider: str) -> bool:
        normalized_provider = normalize_provider_access_slug(provider)
        return bool(
            self._run_transaction(
                lambda conn: self._delete_entity_tx(
                    conn,
                    "provider_access",
                    f"{user_id}#{normalized_provider}",
                )
            )
        )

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
        self._not_implemented("signup")

    def create_acquisition_attribution(self, record: AcquisitionAttribution) -> bool:
        self._not_implemented("create_acquisition_attribution")

    def get_acquisition_attribution(self, workspace_id: str) -> AcquisitionAttribution | None:
        self._not_implemented("get_acquisition_attribution")

    def claim_acquisition_milestones(
        self,
        workspace_id: str,
        milestones: list[str],
        *,
        occurred_at: str,
    ) -> tuple[AcquisitionAttribution | None, list[str]]:
        self._not_implemented("claim_acquisition_milestones")

    def record_acquisition_purchase(
        self,
        workspace_id: str,
        *,
        amount_microdollars: int,
        occurred_at: str,
    ) -> AcquisitionAttribution | None:
        self._not_implemented("record_acquisition_purchase")

    def repair_google_ads_delivery_queue(self, *, since: str, limit: int) -> int:
        self._not_implemented("repair_google_ads_delivery_queue")

    def purge_expired_google_ads_click_ids(self, *, before: str, limit: int) -> int:
        self._not_implemented("purge_expired_google_ads_click_ids")

    def claim_google_ads_deliveries(
        self,
        *,
        limit: int,
        lease_seconds: int,
    ) -> list[GoogleAdsConversion]:
        self._not_implemented("claim_google_ads_deliveries")

    def mark_google_ads_delivery_submitted(
        self,
        *,
        order_id: str,
        occurred_at: str,
        lease_owner: str,
        request_id: str,
    ) -> GoogleAdsConversion | None:
        self._not_implemented("mark_google_ads_delivery_submitted")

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
        self._not_implemented("mark_google_ads_delivery_failed")

    def list_activation_reminders(self, *, limit: int = 100) -> list[ActivationReminderTask]:
        self._not_implemented("list_activation_reminders")

    def delete_activation_reminders(self, reminder_ids: list[str]) -> None:
        self._not_implemented("delete_activation_reminders")

    def claim_activation_reminder(
        self,
        workspace_id: str,
        stage: str,
        *,
        occurred_at: str,
    ) -> tuple[AcquisitionAttribution | None, bool]:
        self._not_implemented("claim_activation_reminder")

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

    def create_workspace(
        self,
        owner_user_id: str,
        name: str,
        *,
        trial_credit_microdollars: int | None = None,
    ) -> Workspace:
        return self._run_transaction(
            lambda conn: self._create_workspace_tx(
                conn,
                owner_user_id,
                name,
                trial_credit_microdollars,
            )
        )

    def list_workspaces_for_user(self, user_id: str) -> list[Workspace]:
        self._not_implemented("list_workspaces_for_user")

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
        return self._run_transaction(lambda conn: self._update_workspace_tx(
            conn, workspace_id, name=name, deleted=deleted, origin_policy=origin_policy,
            billing_paused=billing_paused, billing_pause_reason=billing_pause_reason,
        ))

    def _update_workspace_tx(
        self, conn: Any, workspace_id: str, *, name: str | None = None,
        deleted: bool | None = None, billing_paused: bool | None = None,
        billing_pause_reason: str | None = None,
        origin_policy: str | None = None,
    ) -> Workspace | None:
        workspace = self._read_entity_tx(
            conn, "workspace", workspace_id, Workspace, for_update=True
        )
        if workspace is None:
            return None
        owner = self._read_entity_tx(
            conn, "user", workspace.owner_user_id, User, for_update=True
        )
        if deleted is not None and deleted != workspace.deleted:
            credit = self._read_entity_tx(
                conn, "credit", workspace_id, CreditAccount, for_update=True
            )
            if credit is None:
                raise RuntimeError("workspace is missing its credit account")
            if deleted:
                removed = conn.execute(
                    "DELETE FROM tr_owner_workspace "
                    "WHERE owner_user_id = %s AND workspace_id = %s",
                    (workspace.owner_user_id, workspace_id),
                )
                if removed.rowcount != 1:
                    raise RuntimeError(
                        "active workspace is missing from tr_owner_workspace"
                    )
                changed = conn.execute(
                    "UPDATE tr_credit_balance SET trust_tier = 0, "
                    "trust_latched_at = COALESCE(trust_latched_at, CURRENT_TIMESTAMP), "
                    "updated_at = CURRENT_TIMESTAMP WHERE workspace_id = %s",
                    (workspace_id,),
                )
                if changed.rowcount != credit_shard_count(credit):
                    raise RuntimeError(
                        "archive trust latch did not cover every active shard"
                    )
            else:
                owned = self._require_owner_growth_tx(
                    conn,
                    workspace.owner_user_id,
                    added_shards=credit_shard_count(credit),
                    enforce_count=True,
                )
                self._insert_owner_inventory_tx(
                    conn, workspace.owner_user_id, workspace_id
                )
                if owner is not None:
                    owner.owner_workspace_count = len(owned) + 1
            if deleted and owner is not None:
                owner.owner_workspace_count = len(
                    self._owner_workspace_shards_tx(
                        conn, workspace.owner_user_id
                    )
                )
            workspace.deleted = deleted
        if name is not None:
            workspace.name = name
        if origin_policy is not None:
            workspace.origin_policy = origin_policy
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
        if owner is not None:
            self._write_entity_tx(conn, "user", owner.id, owner)
        self._write_entity_tx(conn, "workspace", workspace_id, workspace)
        return None if workspace.deleted else workspace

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

        def txn(conn: Any) -> TrustOverride:
            workspace = self._read_entity_tx(
                conn, "workspace", workspace_id, Workspace, for_update=True
            )
            account = self._read_entity_tx(
                conn, "credit", workspace_id, CreditAccount, for_update=True
            )
            if workspace is None or workspace.deleted or account is None:
                raise ValueError("workspace_not_found")
            owner = self._read_entity_tx(conn, "user", workspace.owner_user_id, User)
            event_rows = conn.execute(
                "SELECT " + self._trust_event_select() + " FROM tr_trust_event "  # noqa: S608
                "WHERE workspace_id = %s",
                (workspace_id,),
                prepare=False,
            ).fetchall()
            shard_rows = conn.execute(
                "SELECT shard, trust_latched_at FROM tr_credit_balance "
                "WHERE workspace_id = %s ORDER BY shard FOR UPDATE",
                (workspace_id,),
            ).fetchall()
            shard_count = credit_shard_count(account)
            if [int(row[0]) for row in shard_rows] != list(range(shard_count)):
                raise RuntimeError("configured tr_credit_balance shard set is incomplete")
            latches = {row[1] for row in shard_rows}
            if len(latches) != 1:
                raise RuntimeError("replicated trust latch diverged")
            now = dt.datetime.now(dt.UTC)
            decision = compute_trust_tier(
                [self._trust_event_from_row(row) for row in event_rows],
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
                workspace_id,
                int(tier),
                bool(identity_bypass),
                operator_identity.strip(),
                reason.strip(),
                now,
            )
            conn.execute(
                "INSERT INTO tr_trust_override "
                "(workspace_id, tier, identity_bypass, operator_identity, reason, set_at) "
                "VALUES (%s, %s, %s, %s, %s, %s) "
                "ON CONFLICT (workspace_id) DO UPDATE SET "
                "tier = EXCLUDED.tier, identity_bypass = EXCLUDED.identity_bypass, "
                "operator_identity = EXCLUDED.operator_identity, reason = EXCLUDED.reason, "
                "set_at = EXCLUDED.set_at",
                dataclasses.astuple(record),
            )
            updated = conn.execute(
                "UPDATE tr_credit_balance SET trust_tier = %s, "
                "trust_computed_at = %s, trust_override_tier = %s, "
                "updated_at = CURRENT_TIMESTAMP WHERE workspace_id = %s",
                (decision.effective_tier, now, int(tier), workspace_id),
            )
            if updated.rowcount != shard_count:
                raise RuntimeError("trust override did not cover every active shard")
            return record

        return self._run_transaction(txn)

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

        def txn(conn: Any) -> bool:
            existing = conn.execute(
                "SELECT workspace_id, kind FROM tr_trust_event "
                "WHERE provider = %s AND adverse_ref = %s FOR UPDATE",
                ("operator", abuse_ref),
            ).fetchone()
            if existing is not None:
                if str(existing[0]) != workspace_id or str(existing[1]) != "abuse":
                    raise ValueError("abuse_ref_conflict")
                return False
            workspace = self._read_entity_tx(
                conn, "workspace", workspace_id, Workspace, for_update=True
            )
            account = self._read_entity_tx(
                conn, "credit", workspace_id, CreditAccount, for_update=True
            )
            if workspace is None or workspace.deleted or account is None:
                raise ValueError("workspace_not_found")
            rows = conn.execute(
                "SELECT shard, trust_latched_at, billing_pause_causes, pause_epoch "
                "FROM tr_credit_balance WHERE workspace_id = %s ORDER BY shard FOR UPDATE",
                (workspace_id,),
            ).fetchall()
            shard_count = credit_shard_count(account)
            if [int(row[0]) for row in rows] != list(range(shard_count)):
                raise RuntimeError("configured tr_credit_balance shard set is incomplete")
            controls = {
                (row[1], tuple(json.loads(row[2])) if isinstance(row[2], str) else tuple(row[2] or ()))
                for row in rows
            }
            if len(controls) != 1:
                raise RuntimeError("replicated trust controls diverged")
            latched_at, old_causes = next(iter(controls))
            now = dt.datetime.now(dt.UTC)
            event = TrustEvent(
                workspace_id,
                f"abuse:{abuse_ref}",
                "abuse",
                "operator",
                0,
                None,
                abuse_ref,
                now,
                now,
                None,
                None,
                None,
                None,
                "operator",
                "succeeded",
                None,
                0,
                "debited",
                0,
                None,
            )
            inserted = conn.execute(
                "INSERT INTO tr_trust_event (" + self._trust_event_select() + ") "  # noqa: S608
                "VALUES (" + ",".join(["%s"] * 20) + ") "  # noqa: S608
                "ON CONFLICT (provider, adverse_ref, kind) "
                "WHERE adverse_ref IS NOT NULL DO NOTHING",
                dataclasses.astuple(event),
                prepare=False,
            )
            if inserted.rowcount != 1:
                existing = conn.execute(
                    "SELECT workspace_id, kind FROM tr_trust_event "
                    "WHERE provider = %s AND adverse_ref = %s FOR UPDATE",
                    ("operator", abuse_ref),
                ).fetchone()
                if existing is None:
                    raise RuntimeError("operator abuse reference insert disappeared")
                if str(existing[0]) != workspace_id or str(existing[1]) != "abuse":
                    raise ValueError("abuse_ref_conflict")
                return False
            if not self._insert_entity_once_tx(
                conn,
                "trust_abuse",
                f"{workspace_id}#{abuse_ref}",
                {
                    "workspace_id": workspace_id,
                    "abuse_ref": abuse_ref,
                    "operator_identity": operator_identity,
                    "reason": reason,
                    "recorded_at": now.isoformat(),
                },
            ):
                raise RuntimeError("operator abuse audit reference already exists")
            causes = shard_pause_causes({*old_causes, "abuse"})
            updated = conn.execute(
                "UPDATE tr_credit_balance SET trust_tier = 0, "
                "trust_latched_at = COALESCE(trust_latched_at, %s), "
                "billing_pause_causes = %s::jsonb, pause_epoch = COALESCE(pause_epoch, 0) + 1, "
                "updated_at = CURRENT_TIMESTAMP WHERE workspace_id = %s",
                (latched_at or now, json.dumps(causes), workspace_id),
            )
            if updated.rowcount != shard_count:
                raise RuntimeError("abuse latch did not cover every active shard")
            workspace.billing_pause_causes = document_pause_causes(
                causes, workspace.billing_pause_causes
            )
            workspace.billing_paused = True
            workspace.billing_pause_reason = reason
            self._write_entity_tx(conn, "workspace", workspace_id, workspace)
            return True

        return self._run_transaction(txn)

    def clear_workspace_abuse_pause(
        self,
        workspace_id: str,
        *,
        abuse_ref: str,
        operator_identity: str,
        reason: str,
    ) -> bool:
        if not abuse_ref.strip() or not operator_identity.strip() or not reason.strip():
            raise ValueError("abuse_ref, operator identity and reason are required")

        def txn(conn: Any) -> bool:
            audit_id = f"{workspace_id}#{abuse_ref.strip()}"
            if not self._insert_entity_once_tx(
                conn,
                "trust_abuse_clear",
                audit_id,
                {
                    "workspace_id": workspace_id,
                    "abuse_ref": abuse_ref.strip(),
                    "operator_identity": operator_identity.strip(),
                    "reason": reason.strip(),
                    "cleared_at": iso_now(),
                },
            ):
                return False
            workspace = self._read_entity_tx(
                conn, "workspace", workspace_id, Workspace, for_update=True
            )
            account = self._read_entity_tx(
                conn, "credit", workspace_id, CreditAccount, for_update=True
            )
            if workspace is None or workspace.deleted or account is None:
                raise ValueError("workspace_not_found")
            # The shards keep their own causes; the document's document-only
            # causes must neither be lost nor copied onto the shards.
            rows = conn.execute(
                "SELECT shard, billing_pause_causes FROM tr_credit_balance "
                "WHERE workspace_id = %s ORDER BY shard FOR UPDATE",
                (workspace_id,),
            ).fetchall()
            if [int(row[0]) for row in rows] != list(range(credit_shard_count(account))):
                raise RuntimeError("configured tr_credit_balance shard set is incomplete")
            replicated = {
                tuple(json.loads(row[1])) if isinstance(row[1], str) else tuple(row[1] or ())
                for row in rows
            }
            if len(replicated) != 1:
                raise RuntimeError("replicated pause controls diverged")
            causes = shard_pause_causes(set(next(iter(replicated))) - {"abuse"})
            updated = conn.execute(
                "UPDATE tr_credit_balance SET billing_pause_causes = %s::jsonb, "
                "pause_epoch = COALESCE(pause_epoch, 0) + 1, updated_at = CURRENT_TIMESTAMP "
                "WHERE workspace_id = %s",
                (json.dumps(causes), workspace_id),
            )
            if updated.rowcount != credit_shard_count(account):
                raise RuntimeError("abuse clear did not cover every active shard")
            workspace.billing_pause_causes = document_pause_causes(
                causes, workspace.billing_pause_causes
            )
            workspace.billing_paused = bool(workspace.billing_pause_causes)
            workspace.billing_pause_reason = reason.strip()
            self._write_entity_tx(conn, "workspace", workspace_id, workspace)
            return True

        return self._run_transaction(txn)

    def transfer_workspace_ownership(
        self, workspace_id: str, new_owner_user_id: str
    ) -> Workspace:
        def txn(conn: Any) -> Workspace:
            workspace = self._read_entity_tx(
                conn, "workspace", workspace_id, Workspace, for_update=True
            )
            credit = self._read_entity_tx(
                conn, "credit", workspace_id, CreditAccount, for_update=True
            )
            if workspace is None or workspace.deleted or credit is None:
                raise ValueError("workspace_not_found")
            old_owner_user_id = workspace.owner_user_id
            if old_owner_user_id == new_owner_user_id:
                return workspace
            new_owned = self._require_owner_growth_tx(
                conn,
                new_owner_user_id,
                added_shards=credit_shard_count(credit),
                enforce_count=True,
            )
            old_owned = self._owner_workspace_shards_tx(conn, old_owner_user_id)
            removed = conn.execute(
                "DELETE FROM tr_owner_workspace "
                "WHERE owner_user_id = %s AND workspace_id = %s",
                (old_owner_user_id, workspace_id),
            )
            if removed.rowcount != 1:
                raise RuntimeError("active workspace is missing from owner inventory")
            self._insert_owner_inventory_tx(conn, new_owner_user_id, workspace_id)
            old_owner = self._read_entity_tx(
                conn, "user", old_owner_user_id, User, for_update=True
            )
            new_owner = self._read_entity_tx(
                conn, "user", new_owner_user_id, User, for_update=True
            )
            if old_owner is not None:
                old_owner.owner_workspace_count = max(0, len(old_owned) - 1)
                self._write_entity_tx(conn, "user", old_owner.id, old_owner)
            if new_owner is not None:
                new_owner.owner_workspace_count = len(new_owned) + 1
                self._write_entity_tx(conn, "user", new_owner.id, new_owner)
            old_member = self._read_entity_tx(
                conn,
                "member",
                member_id(workspace_id, old_owner_user_id),
                Member,
                for_update=True,
            )
            if old_member is not None:
                old_member.role = "admin"
                self._write_entity_tx(
                    conn,
                    "member",
                    member_id(workspace_id, old_owner_user_id),
                    old_member,
                )
            self._write_entity_tx(
                conn,
                "member",
                member_id(workspace_id, new_owner_user_id),
                Member(workspace_id, new_owner_user_id, "owner"),
            )
            workspace.owner_user_id = new_owner_user_id
            self._write_entity_tx(conn, "workspace", workspace_id, workspace)
            return workspace

        return self._run_transaction(txn)

    def add_members(
        self,
        workspace_id: str,
        emails: list[str],
        role: str = "member",
    ) -> list[Member]:
        users = [self.ensure_user(email) for email in emails]

        def txn(conn: Any) -> list[Member]:
            # Each row once, locked in id order, so two adds naming the same
            # users in different orders cannot deadlock.
            resolved = {
                user_id: self._add_member_tx(conn, workspace_id, user_id, role)
                for user_id in sorted({user.id for user in users})
            }
            return [resolved[user.id] for user in users]

        return self._run_transaction(txn)

    def _add_member_tx(self, conn: Any, workspace_id: str, user_id: str, role: str) -> Member:
        member_key = member_id(workspace_id, user_id)
        member = Member(workspace_id, user_id, role)
        # FOR UPDATE locks no absent row under READ COMMITTED, so a manager row
        # another transaction commits after the read would be overwritten by an
        # upsert. Insert only while the row is absent; when the insert finds
        # one, read it again, now locked. A row removed in between leaves
        # nothing to lock, so try again, a few times, and never write a row
        # this transaction has not locked.
        for _attempt in range(_MEMBER_INSERT_ATTEMPTS):
            existing = self._read_entity_tx(conn, "member", member_key, Member, for_update=True)
            if existing is not None:
                break
            if self._insert_entity_once_tx(conn, "member", member_key, member):
                return member
        else:
            raise StoreConflict("member row kept vanishing between its insert and its read")
        if existing.role in MANAGER_ROLES:
            return existing  # an add never rewrites a manager (MANAGER_ROLES)
        self._write_entity_tx(conn, "member", member_key, member)
        return member

    def remove_members(self, workspace_id: str, user_ids: list[str]) -> None:
        self._not_implemented("remove_members")

    def list_members(self, workspace_id: str) -> list[Member]:
        def operation(conn: Any) -> list[Member]:
            # A LIKE prefix, not an id range: under a locale collation '#' and
            # '$' sort as ignorable punctuation, so a range can match nothing.
            rows = conn.execute(
                "SELECT body FROM tr_entities WHERE kind = %s AND id LIKE %s ESCAPE '\\'"
                " ORDER BY id",
                ("member", self._like_prefix(f"{workspace_id}#")),
            ).fetchall()
            return [Member(**(json.loads(row[0]) if isinstance(row[0], str) else row[0]))
                    for row in rows]

        return self._run_transaction(operation)

    def _user_can_manage_tx(self, conn: Any, user_id: str, workspace_id: str) -> bool:
        member = self._read_entity_tx(conn, "member", member_id(workspace_id, user_id), Member)
        return member is not None and member.role in MANAGER_ROLES

    def user_can_manage(self, user_id: str, workspace_id: str) -> bool:
        member = self._read_entity("member", member_id(workspace_id, user_id), Member)
        return member is not None and member.role in MANAGER_ROLES

    def user_is_member(self, user_id: str, workspace_id: str) -> bool:
        self._not_implemented("user_is_member")

    def get_user(self, user_id: str) -> User | None:
        return self._read_entity("user", user_id, User)

    def close_user_account(self, user_id: str) -> User | None:
        from trusted_router.storage_account_closure import close_postgres
        return close_postgres(self, user_id)

    def set_user_blocked(
        self, user_id: str, *, blocked: bool, operator_identity: str, reason: str
    ) -> bool:
        def txn(conn: Any) -> bool:
            return apply_user_block(
                self._read_entity_tx(conn, "user", user_id, User, for_update=True),
                blocked=blocked,
                operator_identity=operator_identity,
                reason=reason,
                write=lambda kind, key, value: self._write_entity_tx(conn, kind, key, value),
            )

        return self._run_transaction(txn)

    def find_user_by_email(self, email: str) -> User | None:
        record = self._read_entity("email_user", normalize_email(email), dict)
        if record is None:
            return None
        return self.get_user(str(record["user_id"]))

    def find_user_by_wallet(self, address: str) -> User | None:
        record = self._read_entity("wallet_user", address.strip().lower(), dict)
        if record is None:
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
        self._not_implemented("claim_user_username")

    def create_wallet_user(self, address: str) -> User:
        normalized = address.strip().lower()

        def txn(conn: Any) -> User:
            existing = self._read_entity_tx(
                conn, "wallet_user", normalized, dict, for_update=True
            )
            if existing is not None:
                user = self._read_entity_tx(
                    conn, "user", str(existing["user_id"]), User
                )
                if user is not None:
                    return user
                raise RuntimeError("wallet index references a missing user")
            user = User(id=str(uuid.uuid4()), email=None, wallet_address=normalized)
            self._write_entity_tx(conn, "user", user.id, user)
            self._write_entity_tx(
                conn, "wallet_user", normalized, {"user_id": user.id}
            )
            self._create_workspace_tx(conn, user.id, "Personal Workspace", 0)
            return user

        return self._run_transaction(txn)

    def set_user_email(self, user_id: str, email: str) -> User | None:
        self._not_implemented("set_user_email")

    def mark_user_email_verified(self, user_id: str) -> User | None:
        self._not_implemented("mark_user_email_verified")

    def attach_verified_email(self, user_id: str, email: str) -> str:
        normalized_email = normalize_email(email)

        def txn(conn: Any) -> str:
            # Lock the user row first: concurrent attaches for one user
            # serialize here, so neither can replace an address the other
            # has just verified.
            user = self._read_entity_tx(conn, "user", user_id, User, for_update=True)
            if user is None:
                return EMAIL_ATTACH_MISSING_USER
            owner = self._read_entity_tx(
                conn, "email_user", normalized_email, dict, for_update=True
            )
            if owner is not None and str(owner["user_id"]) != user_id:
                return EMAIL_ATTACH_TAKEN
            previous_email = normalize_email(user.email) if user.email else None
            if user.email_verified and previous_email:
                if previous_email != normalized_email:
                    return EMAIL_ATTACH_ALREADY_VERIFIED
                return EMAIL_ATTACH_ATTACHED
            if owner is None and not self._insert_entity_once_tx(
                conn, "email_user", normalized_email, {"user_id": user_id}
            ):
                # Another account inserted the address since the read above.
                return EMAIL_ATTACH_TAKEN
            if previous_email and previous_email != normalized_email:
                previous_owner = self._read_entity_tx(
                    conn, "email_user", previous_email, dict, for_update=True
                )
                if previous_owner is not None and str(previous_owner["user_id"]) == user_id:
                    self._delete_entity_tx(conn, "email_user", previous_email)
            user.email = normalized_email
            user.email_verified = True
            self._write_entity_tx(conn, "user", user.id, user)
            return EMAIL_ATTACH_ATTACHED

        return self._run_transaction(txn)

    def _demote_owner_trust_tx(
        self, conn: Any, owner_user_id: str, *, now: dt.datetime
    ) -> None:
        owned = self._owner_workspace_shards_tx(conn, owner_user_id)
        total_cost = sum(shards for _workspace, shards in owned) * (
            TRUST_REPLICATED_COLUMN_COUNT
        )
        remaining_budget = TRUST_OWNER_MUTATION_BUDGET
        for workspace_id, shard_count in owned:
            cost = shard_count * TRUST_REPLICATED_COLUMN_COUNT
            if total_cost > TRUST_OWNER_MUTATION_BUDGET and cost > remaining_budget:
                conn.execute(
                    "INSERT INTO tr_trust_demotion_remainder "
                    "(owner_user_id, workspace_id, target_identity_ceiling, "
                    "created_at, attempts, last_error) VALUES (%s, %s, 1, %s, 0, NULL) "
                    "ON CONFLICT (owner_user_id, workspace_id) DO UPDATE SET "
                    "target_identity_ceiling = EXCLUDED.target_identity_ceiling, "
                    "last_error = NULL",
                    (owner_user_id, workspace_id, now),
                )
                log.error(
                    "trust.identity_demotion_remainder owner=%s workspace=%s",
                    owner_user_id,
                    workspace_id,
                )
                continue
            remaining_budget -= cost
            override = conn.execute(
                "SELECT identity_bypass FROM tr_trust_override "
                "WHERE workspace_id = %s",
                (workspace_id,),
            ).fetchone()
            if override is not None and bool(override[0]):
                continue
            updated = conn.execute(
                "UPDATE tr_credit_balance SET trust_tier = "
                "CASE WHEN COALESCE(trust_tier, 0) > 1 THEN 1 ELSE COALESCE(trust_tier, 0) END, "
                "trust_computed_at = %s, updated_at = CURRENT_TIMESTAMP "
                "WHERE workspace_id = %s",
                (now, workspace_id),
            )
            if updated.rowcount != shard_count:
                raise RuntimeError("identity demotion did not cover every active shard")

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
        def txn(conn: Any) -> User | None:
            user = self._read_entity_tx(conn, "user", user_id, User, for_update=True)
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
            self._write_entity_tx(conn, "user", user.id, user)
            if was_approved and normalized is not IdentityVerificationStatus.APPROVED:
                self._demote_owner_trust_tx(
                    conn, user_id, now=dt.datetime.now(dt.UTC)
                )
            return user

        return self._run_transaction(txn)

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
        def txn(conn: Any) -> str:
            marker_id = f"veriff#{event_id}"
            if not self._insert_entity_once_tx(
                conn, "webhook_event", marker_id, {"created_at": iso_now()}
            ):
                return "replayed"
            user = self._read_entity_tx(
                conn, "user", user_id, User, for_update=True
            )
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
            self._write_entity_tx(conn, "user", user.id, user)
            if was_approved and normalized is not IdentityVerificationStatus.APPROVED:
                self._demote_owner_trust_tx(
                    conn, user_id, now=dt.datetime.now(dt.UTC)
                )
            return "applied"

        return self._run_transaction(txn)

    def backfill_owner_inventory(self, *, source_version: str, environment: str) -> int:
        if not source_version.strip() or not environment.strip():
            raise ValueError("source_version and environment are required")

        def txn(conn: Any) -> int:
            rows = conn.execute(
                "SELECT body FROM tr_entities WHERE kind = 'workspace' ORDER BY id"
            ).fetchall()
            expected: set[tuple[str, str]] = set()
            for (raw,) in rows:
                data = json.loads(raw) if isinstance(raw, str) else dict(raw)
                workspace = Workspace(
                    **{
                        key: value
                        for key, value in data.items()
                        if key in {field.name for field in dataclasses.fields(Workspace)}
                    }
                )
                if not workspace.deleted and not workspace.federated_home:
                    expected.add((workspace.owner_user_id, workspace.id))
            actual = {
                (str(owner), str(workspace))
                for owner, workspace in conn.execute(
                    "SELECT owner_user_id, workspace_id FROM tr_owner_workspace"
                ).fetchall()
            }
            for owner_user_id, workspace_id in sorted(expected - actual):
                conn.execute(
                    "INSERT INTO tr_owner_workspace (owner_user_id, workspace_id) "
                    "VALUES (%s, %s) "
                    "ON CONFLICT (owner_user_id, workspace_id) DO NOTHING",
                    (owner_user_id, workspace_id),
                )
            for owner_user_id, workspace_id in sorted(actual - expected):
                conn.execute(
                    "DELETE FROM tr_owner_workspace "
                    "WHERE owner_user_id = %s AND workspace_id = %s",
                    (owner_user_id, workspace_id),
                )
            for owner_user_id in sorted({owner for owner, _workspace in expected | actual}):
                user = self._read_entity_tx(
                    conn, "user", owner_user_id, User, for_update=True
                )
                if user is not None:
                    user.owner_workspace_count = sum(
                        owner == owner_user_id for owner, _workspace in expected
                    )
                    self._write_entity_tx(conn, "user", user.id, user)
            now = dt.datetime.now(dt.UTC)
            conn.execute(
                "INSERT INTO tr_trust_backfill "
                "(provider, account_id, environment, source, source_version, "
                "history_start, closed_through, consistency_delay_seconds, "
                "unmatched_count, semantic_mismatch_count, completed_at) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, 0, 0, 0, %s) "
                "ON CONFLICT (provider, account_id, environment, source, source_version) "
                "DO UPDATE SET "
                "history_start = EXCLUDED.history_start, "
                "closed_through = EXCLUDED.closed_through, "
                "consistency_delay_seconds = EXCLUDED.consistency_delay_seconds, "
                "unmatched_count = EXCLUDED.unmatched_count, "
                "semantic_mismatch_count = EXCLUDED.semantic_mismatch_count, "
                "completed_at = EXCLUDED.completed_at",
                (
                    OWNER_INVENTORY_PROVIDER,
                    OWNER_INVENTORY_ACCOUNT_ID,
                    environment.strip(),
                    OWNER_INVENTORY_SOURCE,
                    source_version.strip(),
                    now,
                    now,
                    now,
                ),
            )
            return len(expected ^ actual)

        return self._run_transaction(txn)

    def process_trust_demotion_remainders(self, *, limit: int = 25) -> int:
        if limit <= 0:
            return 0

        def txn(conn: Any) -> int:
            rows = conn.execute(
                "SELECT owner_user_id, workspace_id, target_identity_ceiling "
                "FROM tr_trust_demotion_remainder ORDER BY created_at LIMIT %s FOR UPDATE",
                (int(limit),),
            ).fetchall()
            for owner_user_id, workspace_id, ceiling in rows:
                override = conn.execute(
                    "SELECT identity_bypass FROM tr_trust_override "
                    "WHERE workspace_id = %s",
                    (str(workspace_id),),
                ).fetchone()
                if override is None or not bool(override[0]):
                    conn.execute(
                        "UPDATE tr_credit_balance SET trust_tier = "
                        "CASE WHEN COALESCE(trust_tier, 0) > %s THEN %s ELSE COALESCE(trust_tier, 0) END, "
                        "trust_computed_at = CURRENT_TIMESTAMP, "
                        "updated_at = CURRENT_TIMESTAMP WHERE workspace_id = %s",
                        (int(ceiling), int(ceiling), str(workspace_id)),
                    )
                conn.execute(
                    "DELETE FROM tr_trust_demotion_remainder "
                    "WHERE owner_user_id = %s AND workspace_id = %s",
                    (str(owner_user_id), str(workspace_id)),
                )
            return len(rows)

        return self._run_transaction(txn)

    def begin_phone_verification(
        self, user_id: str, phone: str, channel: str | None = None
    ) -> tuple[str, User] | None:
        self._not_implemented("begin_phone_verification")

    def confirm_phone_verification(self, user_id: str, code: str) -> tuple[str, User | None]:
        self._not_implemented("confirm_phone_verification")

    def cancel_phone_verification(self, user_id: str) -> User | None:
        self._not_implemented("cancel_phone_verification")

    def set_user_phone_last_refused(self, user_id: str, phone: str) -> User | None:
        def txn(conn: Any) -> User | None:
            user = self._read_entity_tx(conn, "user", user_id, User, for_update=True)
            if user is None:
                return None
            user.phone_last_refused = phone
            self._write_entity_tx(conn, "user", user.id, user)
            return user

        return self._run_transaction(txn)

    def set_user_github_identity(
        self, user_id: str, login: str, account_created_at: str | None
    ) -> User | None:
        def txn(conn: Any) -> User | None:
            user = self._read_entity_tx(conn, "user", user_id, User, for_update=True)
            if user is None:
                return None
            user.github_login = login
            user.github_account_created_at = account_created_at
            self._write_entity_tx(conn, "user", user.id, user)
            return user

        return self._run_transaction(txn)

    def set_user_paypal_payer_match(self, user_id: str, matches: bool) -> User | None:
        def txn(conn: Any) -> User | None:
            user = self._read_entity_tx(conn, "user", user_id, User, for_update=True)
            if user is None or user.paypal_payer_email_matches is matches:
                return user
            user.paypal_payer_email_matches = matches
            self._write_entity_tx(conn, "user", user.id, user)
            return user

        return self._run_transaction(txn)

    def clear_user_phone(self, user_id: str) -> User | None:
        self._not_implemented("clear_user_phone")

    # Auth sessions ----------------------------------------------------------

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
        raw = new_api_key(prefix="trsess-v1")
        session = AuthSession(
            hash=new_key_id(prefix="sess"),
            salt=new_hash_salt(),
            secret_hash="",
            lookup_hash=lookup_hash_api_key(raw),
            user_id=user_id,
            provider=provider,
            label=label,
            workspace_id=workspace_id,
            expires_at=self._expires_at(ttl_seconds),
            state=state,
        )
        session.secret_hash = hash_api_key(raw, session.salt)

        def create(conn: Any) -> None:
            self._write_entity_tx(conn, "auth_session", session.hash, session)
            self._write_entity_tx(
                conn,
                "auth_session_lookup",
                session.lookup_hash,
                {"session_id": session.hash},
            )

        self._run_transaction(create)
        return raw, session

    def upgrade_auth_session(self, raw_token: str, *, state: str) -> AuthSession | None:
        self._not_implemented("upgrade_auth_session")

    def set_auth_session_workspace(self, raw_token: str, workspace_id: str) -> AuthSession | None:
        self._not_implemented("set_auth_session_workspace")

    def get_auth_session_by_raw(self, raw_token: str) -> AuthSession | None:
        lookup_hash = lookup_hash_api_key(raw_token)

        def get(conn: Any) -> AuthSession | None:
            lookup = self._read_entity_tx(
                conn,
                "auth_session_lookup",
                lookup_hash,
                dict,
            )
            if lookup is None:
                return None
            session = self._read_entity_tx(
                conn,
                "auth_session",
                str(lookup["session_id"]),
                AuthSession,
            )
            if session is None:
                return None
            if _is_expired(session.expires_at):
                self._delete_entity_tx(conn, "auth_session", session.hash)
                self._delete_entity_tx(conn, "auth_session_lookup", lookup_hash)
                return None
            if verify_api_key(raw_token, session.salt, session.secret_hash):
                user = self._read_entity_tx(conn, "user", session.user_id, User)
                return session if user and not user.disabled else None
            return None

        return self._run_transaction(get)

    def delete_auth_session_by_raw(self, raw_token: str) -> bool:
        lookup_hash = lookup_hash_api_key(raw_token)

        def delete(conn: Any) -> bool:
            lookup = self._read_entity_tx(
                conn,
                "auth_session_lookup",
                lookup_hash,
                dict,
                for_update=True,
            )
            if lookup is None:
                return False
            self._delete_entity_tx(
                conn,
                "auth_session",
                str(lookup["session_id"]),
            )
            return (
                self._delete_entity_tx(
                    conn,
                    "auth_session_lookup",
                    lookup_hash,
                )
                == 1
            )

        return self._run_transaction(delete)

    def session_auth_context(
        self,
        raw_token: str,
        *,
        requested_workspace_id: str | None = None,
    ) -> SessionAuthContext | None:
        """Resolve session principal state in one portable SQL statement."""
        lookup_hash = lookup_hash_api_key(raw_token)

        def resolve(conn: Any) -> SessionAuthContext | None:
            rows = conn.execute(
                _SESSION_AUTH_CONTEXT_SQL,
                (lookup_hash,),
            ).fetchall()
            if not rows:
                return None
            session = _dataclass_from_json(rows[0][0], AuthSession)
            if _is_expired(session.expires_at):
                self._delete_entity_tx(conn, "auth_session", session.hash)
                self._delete_entity_tx(conn, "auth_session_lookup", lookup_hash)
                return None
            if not verify_api_key(raw_token, session.salt, session.secret_hash):
                return None

            user = _dataclass_from_json(rows[0][1], User) if rows[0][1] is not None else None
            memberships: list[tuple[Member, Workspace]] = []
            for _session_body, _user_body, workspace_body, member_body in rows:
                if workspace_body is None or member_body is None:
                    continue
                member = _dataclass_from_json(member_body, Member)
                workspace = _dataclass_from_json(workspace_body, Workspace)
                memberships.append((member, workspace))
            return build_session_auth_context(
                session=session,
                user=user,
                memberships=memberships,
                requested_workspace_id=requested_workspace_id,
            )

        return self._run_transaction(resolve)

    # Wallet, verification, and OAuth one-shot secrets ----------------------

    def create_wallet_challenge(
        self,
        *,
        address: str,
        message: str,
        ttl_seconds: int,
        raw_nonce: str | None = None,
    ) -> tuple[str, WalletChallenge]:
        normalized_address = normalize_wallet_address(address)
        parsed = parse_siwe_challenge_scope(message)
        if raw_nonce is None:
            raw = parsed[1] if parsed is not None else secrets.token_urlsafe(32)
        else:
            raw = raw_nonce
        if parsed is not None and parsed[1] != raw:
            raise ValueError("SIWE message nonce does not match raw_nonce")
        scope_id = wallet_challenge_scope_id(normalized_address, message)
        challenge = WalletChallenge(
            hash=new_key_id(prefix="siwe"),
            salt=new_hash_salt(),
            secret_hash="",
            lookup_hash=lookup_hash_api_key(raw),
            address=normalized_address,
            message=message,
            expires_at=self._expires_at(ttl_seconds),
        )
        challenge.secret_hash = hash_api_key(raw, challenge.salt)

        def create(conn: Any) -> tuple[str, WalletChallenge]:
            # The permanent scope row is also the first-issuance lock. An
            # INSERT .. ON CONFLICT followed by SELECT FOR UPDATE serializes
            # two issuers even when neither saw a previous challenge.
            self._insert_entity_once_tx(
                conn,
                WALLET_CHALLENGE_SCOPE_KIND,
                scope_id,
                {},
            )
            active = self._read_entity_tx(
                conn,
                WALLET_CHALLENGE_SCOPE_KIND,
                scope_id,
                dict,
                for_update=True,
            )
            if active:
                previous_id = active.get("challenge_id")
                previous = (
                    self._read_entity_tx(
                        conn,
                        "wallet_challenge",
                        previous_id,
                        WalletChallenge,
                    )
                    if isinstance(previous_id, str)
                    else None
                )
                if previous is not None and isinstance(previous_id, str):
                    reusable_nonce = reusable_wallet_challenge_nonce(
                        previous,
                        scope_id=scope_id,
                    )
                    if reusable_nonce is not None:
                        return reusable_nonce, previous
                    self._delete_entity_tx(conn, "wallet_challenge", previous_id)
                previous_lookup_hash = active.get("lookup_hash")
                if (
                    isinstance(previous_lookup_hash, str)
                    and previous_lookup_hash != challenge.lookup_hash
                ):
                    self._delete_entity_tx(
                        conn,
                        "wallet_challenge_lookup",
                        previous_lookup_hash,
                    )
            self._write_entity_tx(
                conn,
                "wallet_challenge",
                challenge.hash,
                challenge,
            )
            self._write_entity_tx(
                conn,
                "wallet_challenge_lookup",
                challenge.lookup_hash,
                {"challenge_id": challenge.hash, "scope_id": scope_id},
            )
            self._write_entity_tx(
                conn,
                WALLET_CHALLENGE_SCOPE_KIND,
                scope_id,
                {
                    "challenge_id": challenge.hash,
                    "lookup_hash": challenge.lookup_hash,
                },
            )
            return raw, challenge

        return self._run_transaction(create)

    def consume_wallet_challenge(
        self, raw_nonce: str, *, accepts: Callable[[WalletChallenge], bool] | None = None,
    ) -> WalletChallenge | None:
        lookup_hash = lookup_hash_api_key(raw_nonce)

        def consume(conn: Any) -> WalletChallenge | None:
            lookup = self._read_entity_tx(
                conn,
                "wallet_challenge_lookup",
                lookup_hash,
                dict,
            )
            if not lookup:
                return None
            scope_id = lookup.get("scope_id")
            challenge_id = lookup.get("challenge_id")
            if not isinstance(scope_id, str) or not isinstance(challenge_id, str):
                return None
            # Issuance takes this same lock before replacing either secondary
            # row, so consume and replace cannot both accept different
            # generations for one address.
            active = self._read_entity_tx(
                conn,
                WALLET_CHALLENGE_SCOPE_KIND,
                scope_id,
                dict,
                for_update=True,
            )
            if not active:
                return None
            if active.get("challenge_id") != challenge_id:
                return None
            if active.get("lookup_hash") != lookup_hash:
                return None
            record = self._read_entity_tx(
                conn,
                "wallet_challenge",
                challenge_id,
                WalletChallenge,
                for_update=True,
            )
            if record is None or record.consumed_at is not None:
                return None
            if record.lookup_hash != lookup_hash:
                return None
            if not wallet_challenge_nonce_is_valid(
                record,
                raw_nonce=raw_nonce,
                scope_id=scope_id,
            ):
                return None
            if accepts is not None and not accepts(record):
                return None
            record.consumed_at = iso_now()
            self._write_entity_tx(
                conn,
                "wallet_challenge",
                record.hash,
                record,
            )
            return record

        return self._run_transaction(consume)

    def create_verification_token(
        self,
        *,
        user_id: str,
        purpose: str,
        ttl_seconds: int,
    ) -> tuple[str, VerificationToken]:
        raw = secrets.token_urlsafe(32)
        token = VerificationToken(
            hash=new_key_id(prefix="verify"),
            salt=new_hash_salt(),
            secret_hash="",
            lookup_hash=lookup_hash_api_key(raw),
            user_id=user_id,
            purpose=purpose,
            expires_at=self._expires_at(ttl_seconds),
        )
        token.secret_hash = hash_api_key(raw, token.salt)

        def create(conn: Any) -> None:
            self._write_entity_tx(
                conn,
                "verification_token",
                token.hash,
                token,
            )
            self._write_entity_tx(
                conn,
                "verification_token_lookup",
                token.lookup_hash,
                {"token_id": token.hash},
            )

        self._run_transaction(create)
        return raw, token

    def consume_verification_token(
        self,
        raw_token: str,
        *,
        purpose: str,
    ) -> VerificationToken | None:
        return self._consume_secret(
            raw_secret=raw_token,
            lookup_kind="verification_token_lookup",
            lookup_field="token_id",
            entity_kind="verification_token",
            cls=VerificationToken,
            expiry_field="expires_at",
            purpose=purpose,
        )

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
        raw = raw_code or new_api_key(prefix="auth_code")
        code = OAuthAuthorizationCode(
            hash=new_key_id(prefix="oauth"),
            salt=new_hash_salt(),
            secret_hash="",
            lookup_hash=lookup_hash_api_key(raw),
            workspace_id=workspace_id,
            user_id=user_id,
            app_id=app_id,
            callback_url=callback_url,
            key_label=key_label,
            limit_microdollars=limit_microdollars,
            limit_reset=limit_reset,
            expires_at=expires_at,
            code_challenge=code_challenge,
            code_challenge_method=code_challenge_method,
            code_expires_at=self._expires_at(ttl_seconds),
            spawn_agent=spawn_agent,
            spawn_cloud=spawn_cloud,
            client_app_id=client_app_id,
            scopes=list(scopes or []),
        )
        code.secret_hash = hash_api_key(raw, code.salt)

        def create(conn: Any) -> None:
            self._write_entity_tx(conn, "oauth_code", code.hash, code)
            self._write_entity_tx(
                conn,
                "oauth_code_lookup",
                code.lookup_hash,
                {"code_id": code.hash},
            )

        self._run_transaction(create)
        return raw, code

    def consume_oauth_authorization_code(self, raw_code: str) -> OAuthAuthorizationCode | None:
        return self._consume_secret(
            raw_secret=raw_code,
            lookup_kind="oauth_code_lookup",
            lookup_field="code_id",
            entity_kind="oauth_code",
            cls=OAuthAuthorizationCode,
            expiry_field="code_expires_at",
        )

    def create_consent_request(self, consent: ConsentRequest) -> ConsentRequest:
        self._run_transaction(
            lambda conn: self._write_entity_tx(conn, "consent_request", consent.id, consent)
        )
        return consent

    def get_consent_request(self, consent_id: str) -> ConsentRequest | None:
        return self._read_entity("consent_request", consent_id, ConsentRequest)

    def consume_consent_request(
        self, consent_id: str, *, user_id: str, workspace_id: str, csrf_token: str
    ) -> ConsentRequest | None:
        def consume(conn: Any) -> ConsentRequest | None:
            consent = self._read_entity_tx(
                conn, "consent_request", consent_id, ConsentRequest, for_update=True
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
            self._write_entity_tx(conn, "consent_request", consent.id, consent)
            return consent

        return self._run_transaction(consume)

    def create_oauth_app(self, app: OAuthApp) -> OAuthApp:
        def create(conn: Any) -> OAuthApp:
            if not self._insert_entity_once_tx(conn, "oauth_app", app.id, app):
                raise ValueError("oauth_app_id_taken")
            return app

        return self._run_transaction(create)

    def get_oauth_app(self, app_id: str) -> OAuthApp | None:
        return self._read_entity("oauth_app", app_id, OAuthApp)

    def list_oauth_apps_for_user(self, owner_user_id: str) -> list[OAuthApp]:
        apps = [
            app
            for app in self._list_entities("oauth_app", OAuthApp)
            if app.owner_user_id == owner_user_id
        ]
        return sorted(apps, key=lambda app: (app.created_at, app.id))

    def update_oauth_app(
        self,
        app_id: str,
        *,
        patch: dict[str, Any],
    ) -> OAuthApp | None:
        def update(conn: Any) -> OAuthApp | None:
            app = self._read_entity_tx(conn, "oauth_app", app_id, OAuthApp, for_update=True)
            if app is None:
                return None
            apply_oauth_app_patch(app, patch)
            self._write_entity_tx(conn, "oauth_app", app.id, app)
            return app

        return self._run_transaction(update)

    # Email send blocks ------------------------------------------------------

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
        block = EmailSendBlock(
            email=normalize_email(email), reason=reason, bounce_type=bounce_type,
            feedback_id=feedback_id, mail_class=mail_class, sender_profile=sender_profile,
            acquisition_source=acquisition_source, acquisition_medium=acquisition_medium,
            acquisition_campaign=acquisition_campaign,
        )
        self._run_transaction(
            lambda conn: self._write_entity_tx(conn, "email_block", block.email, block),
        )
        return block

    def is_email_blocked(self, email: str) -> bool:
        return self.get_email_block(email) is not None

    def get_email_block(self, email: str) -> EmailSendBlock | None:
        return self._read_entity("email_block", normalize_email(email), EmailSendBlock)

    def record_sns_message_once(self, message_id: str) -> bool:
        return self._run_transaction(
            lambda conn: self._insert_entity_once_tx(
                conn,
                "sns_message",
                message_id,
                {"created_at": iso_now()},
            )
        )

    def claim_starter_session(
        self, session_key: str, workspace_id: str, *, now: int, window_seconds: int, record: bool = True,
    ) -> str | None:
        def peek(conn: Any) -> str | None:
            # Best-effort gate read on the authorize path: never wait long.
            if self._supports_statement_timeout:
                # Integer milliseconds: pgadapter rejects the quoted unit forms.
                conn.execute(f"SET LOCAL statement_timeout = {STARTER_SESSION_STATEMENT_MS}")
            current = self._read_entity_tx(conn, STARTER_SESSION_KIND, session_key, dict)
            return starter_session_holder(current, workspace_id, now=now, window_seconds=window_seconds)

        if not record:
            return self._run_transaction(peek)

        def txn(conn: Any) -> str | None:
            if self._supports_statement_timeout:
                # Integer milliseconds: pgadapter rejects the quoted unit forms.
                conn.execute(f"SET LOCAL statement_timeout = {STARTER_SESSION_STATEMENT_MS}")
            # Seed the row before locking it: FOR UPDATE cannot lock an absent
            # row under READ COMMITTED, so two first claimers would both win.
            self._insert_entity_once_tx(
                conn, STARTER_SESSION_KIND, session_key, {"workspace_id": workspace_id, "at": now},
            )
            current = self._read_entity_tx(
                conn, STARTER_SESSION_KIND, session_key, dict, for_update=True,
            )
            found = starter_session_holder(current, workspace_id, now=now, window_seconds=window_seconds)
            if found is None and starter_session_needs_write(current, workspace_id, now=now, window_seconds=window_seconds):
                self._write_entity_tx(
                    conn, STARTER_SESSION_KIND, session_key, {"workspace_id": workspace_id, "at": now},
                )
            return found

        return self._run_transaction(txn)

    def claim_retirement_notices(
        self, workspace_id: str, retirement_ids: list[str], *, occurred_at: str,
    ) -> list[str]:
        def txn(conn: Any) -> list[str]:
            # Seed the row before locking it, including two first-time claimers.
            self._insert_entity_once_tx(conn, "retirement_notice", workspace_id, {})
            notices = self._read_entity_tx(
                conn, "retirement_notice", workspace_id, dict, for_update=True,
            ) or {}
            claimed = sorted(set(retirement_ids) - notices.keys())
            if claimed:
                notices.update(dict.fromkeys(claimed, occurred_at))
                self._write_entity_tx(conn, "retirement_notice", workspace_id, notices)
            return claimed

        return self._run_transaction(txn)

    def reserved_resale_position_page(self, *, cursor: str | None = None, limit: int = 100) -> dict[str, Any]:
        if not 1 <= limit <= 100:
            raise ValueError("Invalid reservation page size")

        def txn(tx: Any) -> dict[str, Any]:
            rows = tx.execute("SELECT id FROM tr_entities WHERE kind=%s AND id>%s ORDER BY id LIMIT %s",
                              ("nyte_position", cursor or "", limit + 1)).fetchall()
            ids = [row[0] for row in rows]
            return {"ids": ids[:limit], "cursor": ids[limit - 1] if len(ids) > limit else None}

        return self._run_transaction(txn)

    def reserved_resale(self, command: dict[str, Any]) -> dict[str, Any]:
        from trusted_router.storage_resale import execute

        def txn(tx: Any) -> dict[str, Any]:
            self._insert_entity_once_tx(tx, "nyte_mutex", "v1", {})
            self._read_entity_tx(tx, "nyte_mutex", "v1", dict, for_update=True)
            return execute(
                # Serialize eligibility with notification completion as well
                # as competing NYTE ledger commands (ordinary Postgres is RC).
                lambda kind, key: self._read_entity_tx(tx, kind, key, dict, for_update=kind == "reserved_notification") or {},
                lambda kind, key, row: self._write_entity_tx(tx, kind, key, row),
                command,
            )

        return self._run_transaction(txn)

    def claim_reserved_notification(self, session_id: str, owner: str, *, now: int) -> tuple[str, int]:
        def txn(tx: Any) -> tuple[str, int]:
            self._insert_entity_once_tx(tx, "reserved_notification", session_id, {"sent": False})
            row = self._read_entity_tx(tx, "reserved_notification", session_id, dict, for_update=True) or {}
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

        return self._run_transaction(txn)

    def finish_reserved_notification(self, session_id: str, owner: str, *, sent: bool) -> None:
        def txn(tx: Any) -> None:
            row = self._read_entity_tx(tx, "reserved_notification", session_id, dict, for_update=True) or {}
            if row.get("owner") == owner:
                row.update(sent=sent, lease_until=0)
                self._write_entity_tx(tx, "reserved_notification", session_id, row)

        self._run_transaction(txn)

    def managed_key_promoted(self, provider: str, generation: str) -> bool:
        return self._read_entity("managed_key_promotion", f"{provider}#{generation}", dict) is not None

    def record_managed_key_promotion(self, provider: str, generation: str) -> None:
        self._run_transaction(lambda conn: self._insert_entity_once_tx(
            conn, "managed_key_promotion", f"{provider}#{generation}", {"promoted": True},
        ))

    def record_webhook_event_once(self, source: str, event_id: str) -> bool:
        return self._run_transaction(
            lambda conn: self._insert_entity_once_tx(
                conn,
                "webhook_event",
                f"{source}#{event_id}",
                {"created_at": iso_now()},
            )
        )

    def webhook_event_recorded(self, source: str, event_id: str) -> bool:
        return self._read_entity("webhook_event", f"{source}#{event_id}", dict) is not None

    # API keys ---------------------------------------------------------------

    def _write_key_limit_caps_tx(
        self, conn: Any, key: ApiKey, *, create_if_missing: bool = False
    ) -> None:
        """The one writer of tr_key_limit's limit columns on Postgres.

        Postgres key-limit rows are single-shard by construction. Keeping all
        cap writes here makes a future or damaged multi-shard layout fail
        closed instead of replicating a full cap across shards or updating no
        row while reporting success.

        It also holds the strict-key rule against the stored row, in the same
        transaction: a budget_strict key whose row has no limit never gains
        one (StrictKeyFirstLimit), whatever wrote the entity. With
        ``create_if_missing`` (key creation, a federated key's first write) a
        key with no row gets one, inserted with its limits.
        """
        rows = self._key_limit_caps_rows_tx(conn, key.hash)
        if not rows and create_if_missing:
            inserted = conn.execute(
                "INSERT INTO tr_key_limit"
                " (workspace_id, key_hash, shard, limit_micro, include_byok,"
                " day_limit_micro, week_limit_micro, month_limit_micro,"
                " source_updated_at, updated_at)"
                " VALUES (%s, %s, 0, %s::bigint, %s, %s::bigint, %s::bigint, %s::bigint,"
                " CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
                " ON CONFLICT (workspace_id, key_hash, shard) DO NOTHING",
                (
                    key.workspace_id,
                    key.hash,
                    _int8_param(key.limit_microdollars),
                    key.include_byok_in_limit,
                    _int8_param(key.limit_daily_microdollars),
                    _int8_param(key.limit_weekly_microdollars),
                    _int8_param(key.limit_monthly_microdollars),
                ),
                prepare=False,
            )
            if inserted.rowcount == 1:
                return
            # A concurrent first write inserted the row: hold this write to
            # the rule against what it wrote.
            rows = self._key_limit_caps_rows_tx(conn, key.hash)
        layout = [(str(row[0]), int(row[1])) for row in rows]
        expected = [(key.workspace_id, 0)]
        if layout != expected:
            shards = [shard for _workspace_id, shard in layout]
            raise RuntimeError(
                f"cannot write caps for key_hash={key.hash}: "
                f"shard_count={len(layout)}, shards={shards}; exactly one row at "
                "shard 0 is required; distributing a cap across shards is not "
                "implemented on this backend"
            )
        stored_limit = any(value is not None for value in rows[0][2:])
        if key.budget_strict and not stored_limit and has_spend_limit(key):
            raise StrictKeyFirstLimit()
        cursor = conn.execute(
            "UPDATE tr_key_limit SET"
            " limit_micro = %s::bigint, include_byok = %s,"
            " day_limit_micro = %s::bigint,"
            " week_limit_micro = %s::bigint,"
            " month_limit_micro = %s::bigint,"
            " updated_at = CURRENT_TIMESTAMP"
            " WHERE workspace_id = %s AND key_hash = %s AND shard = 0",
            (
                _int8_param(key.limit_microdollars),
                key.include_byok_in_limit,
                _int8_param(key.limit_daily_microdollars),
                _int8_param(key.limit_weekly_microdollars),
                _int8_param(key.limit_monthly_microdollars),
                key.workspace_id,
                key.hash,
            ),
            prepare=False,
        )
        if cursor.rowcount != 1:
            raise RuntimeError(
                f"cannot write caps for key_hash={key.hash}: cap UPDATE affected "
                f"{cursor.rowcount} rows; exactly one row at shard 0 is required"
            )

    @staticmethod
    def _key_limit_caps_rows_tx(conn: Any, key_hash: str) -> list[Any]:
        """A key's tr_key_limit rows (workspace, shard, then its four limits),
        locked for this transaction."""
        return list(
            conn.execute(
                "SELECT workspace_id, shard, limit_micro, day_limit_micro,"
                " week_limit_micro, month_limit_micro FROM tr_key_limit"
                " WHERE key_hash = %s ORDER BY workspace_id, shard FOR UPDATE",
                (key_hash,),
                prepare=False,
            ).fetchall()
        )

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
        validated_scopes = validate_api_key_scopes(scopes, management=management)
        raw = raw_key or new_api_key()
        key = ApiKey(
            hash=new_key_id(),
            salt=new_hash_salt(),
            secret_hash="",
            lookup_hash=lookup_hash_api_key(raw),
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
        )
        key.secret_hash = hash_api_key(raw, key.salt)

        def create(conn: Any) -> None:
            self._write_entity_tx(conn, "api_key", key.hash, key)
            self._write_entity_tx(
                conn,
                "api_key_lookup",
                key.lookup_hash,
                {"key_id": key.hash},
            )
            self._write_entity_tx(
                conn,
                "api_key_by_workspace",
                workspace_key_id(workspace_id, key.hash),
                {"key_id": key.hash},
            )
            self._write_key_limit_caps_tx(conn, key, create_if_missing=True)

        self._run_transaction(create)
        return raw, key

    def get_key_by_hash(self, key_hash: str) -> ApiKey | None:
        return self._read_entity("api_key", key_hash, ApiKey)

    def typed_key_usage(
        self,
        key_hash: str,
        *,
        allow_stale: bool = False,
    ) -> dict[str, Any] | None:
        self._not_implemented("typed_key_usage")

    def upsert_federated_api_key(self, record: dict[str, Any]) -> ApiKey:
        """Persist a key record resolved from the home plane.

        Identity only: no salt/secret_hash (a peer never holds home-issued
        key material) and NO credits — a federated key seeds at ZERO local
        balance, because copying a balance mints money. Spending on this
        plane requires an explicit transfer.

        The shadow workspace is written in the SAME transaction as the key.
        A key without its workspace 403s on every request (the authorize path
        reads the workspace before it reads credits), so the two must commit
        together or not at all — a half-written pair would be a permanently
        broken key that looks successfully federated.
        """
        key = federated_api_key_from_record(record)
        workspace = federated_workspace_from_record(record)

        def upsert(conn: Any) -> ApiKey:
            self._materialize_federated_workspace_tx(conn, workspace)
            self._write_entity_tx(conn, "api_key", key.hash, key)
            # The reader (get_key_by_lookup_hash) indexes this by "key_id",
            # matching create_key. Writing "key_hash" here made the FIRST
            # federated request work — _federate_api_key returns the record
            # directly — and every request after it raise KeyError, which is
            # exactly the shape a naive smoke test passes.
            self._write_entity_tx(conn, "api_key_lookup", key.lookup_hash, {"key_id": key.hash})
            # A typed key-limit row is MANDATORY: the typed authorize path
            # fail-closes with KEY_MISSING when a key has a JSON entity but
            # no typed row, which would 402 every federated user. Limits come
            # from the home record; usage and reserved start at zero.
            self._write_key_limit_caps_tx(conn, key, create_if_missing=True)
            return key

        return self._run_transaction(upsert)

    def _materialize_federated_workspace_tx(self, conn: Any, workspace: Workspace) -> None:
        """Write (or refresh) the shadow workspace a federated key needs.

        Two guards, both of which protect money or a real tenant:

        * A pre-existing NON-federated workspace with this id is a directory
          COLLISION. Overwriting it would replace a real tenant's workspace
          with an ownerless shadow, so this raises loudly instead. Refusing to
          federate one key is recoverable; silently destroying a workspace is
          not.
        * The credit-balance row is inserted with
          ``ON CONFLICT (workspace_id, shard) DO NOTHING``, at ZERO.
          Re-federating a key must never reset a balance that a completed
          credit transfer already funded. An upsert here would silently delete
          transferred money on the next cache miss.
        """
        if not workspace.id:
            raise ValueError("federated record carries no workspace_id")
        # Locked: the merge below keeps local causes from this read.
        existing = self._read_entity_tx(
            conn, "workspace", workspace.id, Workspace, for_update=True
        )
        if existing is not None and not existing.federated_home:
            raise StoreConflict(
                f"workspace {workspace.id} exists locally and is not federated; "
                "refusing to overwrite it with a federated shadow"
            )
        if existing is not None:
            workspace = refreshed_shadow(existing, workspace)
        self._write_entity_tx(conn, "workspace", workspace.id, workspace)
        conn.execute(
            "INSERT INTO tr_credit_balance "
            "(workspace_id, shard, total_credits, total_usage, reserved, "
            " source_updated_at, updated_at) "
            "VALUES (%s, 0, 0, 0, 0, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP) "
            "ON CONFLICT (workspace_id, shard) DO NOTHING",
            (workspace.id,),
            prepare=False,
        )

    def get_key_by_lookup_hash(self, lookup_hash: str) -> ApiKey | None:
        lookup = self._read_entity("api_key_lookup", lookup_hash, dict)
        if lookup is None:
            return None
        return self.get_key_by_hash(str(lookup["key_id"]))

    def get_key_by_raw(self, raw_key: str) -> ApiKey | None:
        key = self.get_key_by_lookup_hash(lookup_hash_api_key(raw_key))
        if key is not None and verify_api_key(
            raw_key,
            key.salt,
            key.secret_hash,
        ):
            return key
        return None

    def api_key_auth_context(self, raw_key: str) -> ApiKeyAuthContext | None:
        """Resolve and verify an API key with its workspace and creator in one query."""
        lookup_hash = lookup_hash_api_key(raw_key)

        def resolve(conn: Any) -> ApiKeyAuthContext | None:
            row = conn.execute(
                _API_KEY_AUTH_CONTEXT_SQL,
                (lookup_hash,),
            ).fetchone()
            if row is None:
                return None
            api_key = _dataclass_from_json(row[0], ApiKey)
            if not verify_api_key(raw_key, api_key.salt, api_key.secret_hash):
                return None
            workspace = _dataclass_from_json(row[1], Workspace) if row[1] is not None else None
            if workspace is not None and workspace.deleted:
                workspace = None
            creator = _dataclass_from_json(row[2], User) if row[2] is not None else None
            return ApiKeyAuthContext(
                api_key=api_key,
                workspace=workspace,
                creator_disabled=creator is not None and creator.disabled,
            )

        return self._run_transaction(resolve)

    def list_keys(self, workspace_id: str) -> list[ApiKey]:
        self._not_implemented("list_keys")

    def list_api_keys_with_usage(
        self,
        workspace_id: str,
        *,
        limit: int | None = None,
        offset: int = 0,
        include_disabled: bool = True,
    ) -> list[ApiKeyUsageSnapshot]:
        """Portable one-statement key-management page projection."""

        def read(conn: Any) -> list[ApiKeyUsageSnapshot]:
            rows = conn.execute(
                _CONSOLE_API_KEYS_SQL,
                (
                    workspace_id, workspace_id, include_disabled,
                    Int8(limit if limit is not None else 2**63 - 1),
                    Int8(min(offset, 2**63 - 1)), workspace_id,
                ),
            ).fetchall()
            grouped: dict[str, tuple[ApiKey, list[list[Any]]]] = {}
            for row in rows:
                api_key = api_key_from_json(row[0])
                if api_key.workspace_id != workspace_id:
                    continue
                entry = grouped.setdefault(api_key.hash, (api_key, []))
                if row[1] is not None:
                    entry[1].append(list(row[1:]))
            return [
                api_key_usage_snapshot(api_key, usage_rows)
                for api_key, usage_rows in grouped.values()
            ]

        return self._run_transaction(read)

    def delete_key(self, key_hash: str) -> bool:
        return self._delete_keys_batch([key_hash], workspace_id=None)[key_hash]

    def delete_keys(self, workspace_id: str, key_hashes: list[str]) -> dict[str, bool]:
        hashes = sorted(set(key_hashes))
        results: dict[str, bool] = {}
        for start in range(0, len(hashes), 100):
            results.update(self._delete_keys_batch(hashes[start:start + 100], workspace_id))
        return results

    def record_chat_browser_key(
        self, workspace_id: str, user_id: str, key_hash: str, *, expires_at: str | None = None,
    ) -> None:
        self._run_transaction(lambda conn: self._write_entity_tx(
            conn,
            CHAT_BROWSER_KEY_INDEX_KIND,
            chat_browser_key_index_id(workspace_id, user_id, key_hash),
            chat_browser_key_index_body(workspace_id, user_id, key_hash, expires_at),
        ))

    @staticmethod
    def _chat_browser_key_index_range(workspace_id: str, user_id: str) -> tuple[Any, ...]:
        prefix = chat_browser_key_index_prefix(workspace_id, user_id)
        return (CHAT_BROWSER_KEY_INDEX_KIND, prefix, chat_browser_key_index_upper(prefix))

    def _chat_browser_key_index(self, workspace_id: str, user_id: str) -> list[tuple[str, Any]]:
        def read(conn: Any) -> list[tuple[str, Any]]:
            rows = conn.execute(
                _CHAT_BROWSER_KEY_INDEX_SQL,
                self._chat_browser_key_index_range(workspace_id, user_id),
            ).fetchall()
            prefix = chat_browser_key_index_prefix(workspace_id, user_id)
            return [(str(row[1]), row[2]) for row in rows if str(row[0]).startswith(prefix)]

        return self._run_transaction(read)

    def chat_browser_key_hashes(self, workspace_id: str, user_id: str) -> list[str]:
        return [key_hash for key_hash, _ in self._chat_browser_key_index(workspace_id, user_id)]

    def list_chat_browser_keys(
        self, workspace_id: str, user_id: str, *, key_hashes: list[str] | None = None,
    ) -> list[ApiKeyUsageSnapshot]:
        wanted = None if key_hashes is None else set(key_hashes)

        def read(conn: Any) -> list[ApiKeyUsageSnapshot]:
            rows = conn.execute(
                _CHAT_BROWSER_KEYS_SQL,
                (workspace_id, *self._chat_browser_key_index_range(workspace_id, user_id)),
            ).fetchall()
            grouped: dict[str, tuple[ApiKey, list[list[Any]]]] = {}
            for row in rows:
                api_key = api_key_from_json(row[0])
                if not is_users_chat_browser_key(api_key, workspace_id, user_id):
                    continue
                if wanted is not None and api_key.hash not in wanted:
                    continue
                entry = grouped.setdefault(api_key.hash, (api_key, []))
                if row[1] is not None:
                    entry[1].append(list(row[1:]))
            return [
                api_key_usage_snapshot(api_key, usage_rows)
                for api_key, usage_rows in grouped.values()
            ]

        return self._run_transaction(read)

    def forget_chat_browser_keys(
        self, workspace_id: str, user_id: str, key_hashes: list[str],
    ) -> None:
        if not key_hashes:
            return
        ids = [chat_browser_key_index_id(workspace_id, user_id, h) for h in key_hashes]
        self._run_transaction(lambda conn: conn.execute(
            "DELETE FROM tr_entities WHERE kind = %s AND id = ANY(%s)",
            (CHAT_BROWSER_KEY_INDEX_KIND, ids),
        ))

    def forget_expired_chat_browser_keys(
        self, workspace_id: str, user_id: str, *, expired_before: str,
    ) -> None:
        expired = [
            key_hash
            for key_hash, expires_at in self._chat_browser_key_index(workspace_id, user_id)
            if chat_browser_key_index_expired({"expires_at": expires_at}, expired_before)
        ]
        self.forget_chat_browser_keys(workspace_id, user_id, expired)

    def _delete_keys_batch(
        self, key_hashes: list[str], workspace_id: str | None,
    ) -> dict[str, bool]:
        def delete(conn: Any) -> dict[str, bool]:
            rows = conn.execute(
                "SELECT id, body FROM tr_entities WHERE kind = %s "
                "AND id = ANY(%s) ORDER BY id FOR UPDATE",
                ("api_key", key_hashes),
            ).fetchall()
            results = dict.fromkeys(key_hashes, False)
            keys = []
            for key_id, body in rows:
                key = api_key_from_json(body)
                if key.hash != key_id or (
                    workspace_id is not None and key.workspace_id != workspace_id
                ):
                    continue
                results[key_id] = True
                keys.append(key)
            if keys:
                for kind, ids in (
                    ("api_key", [key.hash for key in keys]),
                    ("api_key_lookup", [key.lookup_hash for key in keys]),
                    ("api_key_by_workspace", [
                        workspace_key_id(key.workspace_id, key.hash) for key in keys
                    ]),
                ):
                    conn.execute(
                        "DELETE FROM tr_entities WHERE kind = %s AND id = ANY(%s)",
                        (kind, ids),
                    )
                # Preserve the existing Postgres single-delete counter cleanup.
                for owner in sorted({key.workspace_id for key in keys}):
                    conn.execute(
                        "DELETE FROM tr_key_limit WHERE workspace_id = %s AND key_hash = ANY(%s)",
                        (owner, [key.hash for key in keys if key.workspace_id == owner]),
                    )
            return results

        return self._run_transaction(delete)

    def reserve_key_limit(
        self,
        key_hash: str,
        amount_microdollars: int,
        *,
        usage_type: UsageType | str,
    ) -> KeyLimitReserveResult:
        """Hold `amount` against this key's caps, or raise.

        Mirrors InMemoryApiKeys.reserve_limit (storage_keys.py), which is the
        semantic reference the conformance suite pins:

          * BYOK spend on a key that excludes BYOK is a NO-OP — lifetime cap
            and windows both.
          * Window limits are checked FIRST and independently of the lifetime
            cap, raising KeyWindowLimitExceeded with the authoritative verdict
            so the gateway can answer 429 without re-reading the window.
            In-flight `reserved` is deliberately not counted toward windows,
            matching the typed authorize check.
          * A key with no lifetime limit is uncapped: no-op after windows.
          * Otherwise reserve conditionally; 0 rows updated means the
            predicate failed, i.e. insufficient headroom.

        The conditional UPDATE is a single statement so two concurrent
        reserves cannot both pass the predicate. On DSQL a contended key is a
        hot row and loses the race with a 40001 abort, which _run_transaction
        retries.
        """
        decision_now = utcnow()
        window_floor_map = window_floors(decision_now)
        from contextlib import ExitStack

        from trusted_router.strict_budget import StrictBudgetBusy, strict_budget_slot

        strict_slots = ExitStack()
        strict_deadline: float | None = None

        def reserve(conn: Any) -> KeyLimitReserveResult:
            nonlocal strict_deadline
            row = conn.execute(
                "SELECT key_limit.limit_micro, key_limit.usage,"
                " key_limit.byok_usage, key_limit.reserved, key_limit.include_byok,"
                " key_limit.day_limit_micro, key_limit.week_limit_micro,"
                " key_limit.month_limit_micro, key_limit.day_usage,"
                " key_limit.day_start, key_limit.week_usage, key_limit.week_start,"
                " key_limit.month_usage, key_limit.month_start,"
                " key_record.body ->> 'budget_alert_only',"
                " key_record.body ->> 'budget_strict'"
                " FROM tr_key_limit AS key_limit"
                " LEFT JOIN tr_entities AS key_record"
                "   ON key_record.kind = 'api_key'"
                "  AND key_record.id = key_limit.key_hash"
                " WHERE key_limit.key_hash = %s AND key_limit.shard = 0",
                (key_hash,),
                prepare=False,
            ).fetchone()
            if row is None:
                # No typed row: nothing to enforce here. The gateway's own
                # KEY_MISSING handling covers the typed-authorize path.
                return KeyLimitReserveResult(None, 0)
            (
                limit_micro,
                _usage,
                _byok_usage,
                _reserved,
                include_byok,
                day_limit,
                week_limit,
                month_limit,
                day_usage,
                day_start,
                week_usage,
                week_start,
                month_usage,
                month_start,
                budget_alert_only_raw,
                budget_strict_raw,
            ) = row

            if _is_byok(usage_type) and not include_byok:
                return KeyLimitReserveResult(None, 0)

            strict = str(budget_strict_raw).lower() in {"1", "true"}
            if strict:
                if strict_deadline is None:
                    strict_deadline = strict_slots.enter_context(strict_budget_slot(key_hash))
                remaining = strict_deadline - time.monotonic()
                if remaining <= 0:
                    raise StrictBudgetBusy("Strict budget authorization timed out; retry")
                if self._supports_statement_timeout:
                    # Integer milliseconds work on both Postgres and PGAdapter.
                    conn.execute(f"SET LOCAL statement_timeout = {max(1, int(remaining * 1000))}")

            decision: KeyWindowLimitDecision | None = None
            budget_alert_only = str(budget_alert_only_raw).lower() in {"1", "true"}
            if not budget_alert_only:
                # Lazy windows: a NULL or stale *_start means the window has
                # not started in this period, so its usage reads as ZERO. No
                # reset job exists (or could silently stop and leave keys
                # stuck over limit).
                windows = (
                    ("daily", day_limit, day_usage, day_start),
                    ("weekly", week_limit, week_usage, week_start),
                    ("monthly", month_limit, month_usage, month_start),
                )
                window_limits: dict[str, int] = {}
                used_by_window: dict[str, int] = {}
                for name, limit, used, started in windows:
                    if limit is None:
                        continue
                    floor = window_floor_map[name]
                    current = (
                        0
                        if started is None or _as_utc(started) < floor
                        else int(used or 0)
                    )
                    window_limits[name] = int(limit)
                    used_by_window[name] = current + (int(_reserved or 0) if strict else 0)
                decision = decide_key_window_limits(
                    window_limits,
                    used_by_window,
                    amount_microdollars,
                    now=decision_now,
                )
                if decision is not None and not decision.allowed:
                    raise KeyWindowLimitExceeded(decision)

            if limit_micro is None and not strict:
                return KeyLimitReserveResult(decision, 0)

            if strict:
                consumed = int(_usage or 0) + (int(_byok_usage or 0) if include_byok else 0)
                if limit_micro is not None and consumed + int(_reserved or 0) + amount_microdollars > int(limit_micro):
                    raise KeyLimitExceeded(decision)
                sql = (
                    "UPDATE tr_key_limit SET reserved = reserved + %s, updated_at = CURRENT_TIMESTAMP"
                    " WHERE key_hash = %s AND shard = 0"
                    " AND (limit_micro IS NULL OR limit_micro - usage"
                    " - CASE WHEN include_byok THEN byok_usage ELSE 0 END - reserved >= %s)"
                )
                params: list[Any] = [_int8_param(amount_microdollars), key_hash, _int8_param(amount_microdollars)]
                if not budget_alert_only:
                    for window, prefix in (("daily", "day"), ("weekly", "week"), ("monthly", "month")):
                        sql += (
                            f" AND ({prefix}_limit_micro IS NULL OR {prefix}_limit_micro"
                            f" - CASE WHEN {prefix}_start IS NULL OR {prefix}_start < %s"
                            f" THEN 0 ELSE {prefix}_usage END - reserved >= %s)"
                        )
                        params.extend((window_floor_map[window], _int8_param(amount_microdollars)))
                if conn.execute(sql, params, prepare=False).rowcount != 1:
                    # The statement lost a concurrent headroom race. Retry the
                    # whole transaction to produce a fresh authoritative verdict.
                    raise psycopg.errors.SerializationFailure("strict budget headroom changed")
                return KeyLimitReserveResult(decision, amount_microdollars)

            updated = conn.execute(
                "UPDATE tr_key_limit"
                " SET reserved = reserved + %s, updated_at = CURRENT_TIMESTAMP"
                " WHERE key_hash = %s AND shard = 0"
                " AND limit_micro IS NOT NULL"
                " AND limit_micro - usage"
                "     - CASE WHEN include_byok THEN byok_usage ELSE 0 END"
                "     - reserved >= %s",
                (
                    _int8_param(amount_microdollars),
                    key_hash,
                    _int8_param(amount_microdollars),
                ),
                prepare=False,
            ).rowcount
            if updated == 0:
                raise KeyLimitExceeded(decision)
            return KeyLimitReserveResult(decision, amount_microdollars)

        try:
            return self._run_transaction(reserve)
        finally:
            strict_slots.close()

    def settle_key_limit(
        self,
        key_hash: str,
        reserved_microdollars: int,
        actual_microdollars: int,
        *,
        usage_type: UsageType | str,
    ) -> None:
        """Release the hold and roll the window counters by the ACTUAL cost.

        The lifetime `usage` column is booked by add_generation, not here —
        same split as InMemory, where settle_limit only releases the hold and
        add_usage books the spend. The window counters ARE rolled here because
        nothing else does it, using the same lazy floor as reserve: a window
        whose start is missing or stale restarts at this settlement rather
        than accumulating across periods.
        """
        self._release_key_hold(
            key_hash,
            reserved_microdollars,
            usage_type=usage_type,
            window_amount=max(0, int(actual_microdollars)),
        )

    def refund_key_limit(
        self,
        key_hash: str,
        reserved_microdollars: int,
        *,
        usage_type: UsageType | str,
    ) -> None:
        """Release the hold without booking any spend (the request failed)."""
        self._release_key_hold(
            key_hash,
            reserved_microdollars,
            usage_type=usage_type,
            window_amount=0,
        )

    # Deferred settlement ---------------------------------------------------

    def _reserve_deferred_outstanding_tx(
        self,
        conn: Any,
        workspace_id: str,
        amount_microdollars: int,
        *,
        cap_microdollars: int,
    ) -> None:
        """Admit `amount` of deferred spend, or raise at the cap.

        ONE conditional UPDATE, rowcount-gated — the same shape as `reserve`
        and `reserve_key_limit`, and for the same reason. A read-then-check
        would bound nothing: authorize-to-settle spans an entire provider
        stream, so N concurrent requests would each read the same stale total
        and each admit, and the cap this feature advertises as its worst-case
        exposure would be advisory. The conditional UPDATE is what makes the
        number true.

        Takes `conn` rather than opening its own transaction: the caller runs
        it inside the authorization insert, so the admission and the record it
        admits commit together or not at all.
        """
        amount = max(0, int(amount_microdollars))
        for _attempt in (1, 2):
            cursor = conn.execute(
                "UPDATE tr_deferred_outstanding SET"
                "   outstanding = outstanding + %s"
                " , updated_at = CURRENT_TIMESTAMP"
                " WHERE workspace_id = %s AND outstanding + %s <= %s",
                (amount, workspace_id, amount, int(cap_microdollars)),
                prepare=False,
            )
            if cursor.rowcount == 1:
                return
            # Either the row does not exist yet (first deferred spend for this
            # workspace) or the cap refused. Seeding is insert-once, so a
            # concurrent seeder does not clobber a live counter; the retry
            # then re-runs the SAME conditional statement, which is what keeps
            # the cap authoritative on the second pass too.
            seeded = conn.execute(
                "INSERT INTO tr_deferred_outstanding"
                "   (workspace_id, outstanding, dead_lettered, updated_at)"
                " VALUES (%s, 0, 0, CURRENT_TIMESTAMP)"
                " ON CONFLICT (workspace_id) DO NOTHING",
                (workspace_id,),
                prepare=False,
            )
            if seeded.rowcount != 1:
                break
        raise DeferredSettlementCapReached(
            f"deferred settlement cap reached for workspace {workspace_id}"
        )

    def _adjust_deferred_outstanding_tx(
        self, conn: Any, workspace_id: str, delta_microdollars: int
    ) -> None:
        """Move the counter by a signed delta, clamped at zero.

        GREATEST is not defensive dressing: settle adjusts by
        (actual - estimate), and an actual smaller than its estimate is the
        common case, so the clamp is what keeps an arithmetic underflow from
        turning into negative debt that silently hands a workspace headroom
        it never earned.
        """
        conn.execute(
            "UPDATE tr_deferred_outstanding SET"
            "   outstanding = GREATEST(outstanding + %s, 0)"
            " , updated_at = CURRENT_TIMESTAMP"
            " WHERE workspace_id = %s",
            (int(delta_microdollars), workspace_id),
            prepare=False,
        )

    def release_deferred_outstanding(self, workspace_id: str, amount_microdollars: int) -> None:
        """Hand back an admitted amount (a cap-refused request unwinding)."""
        self._run_transaction(
            lambda conn: self._adjust_deferred_outstanding_tx(
                conn, workspace_id, -max(0, int(amount_microdollars))
            )
        )

    def pending_home_settlements(self, *, limit: int = 50) -> list[dict[str, Any]]:
        """ELIGIBLE pending debt rows, most-overdue first.

        Eligibility is next_attempt_at <= now: a clamped or outage-bumped row
        waits out its backoff instead of being re-presented every pass while
        eligible rows behind it starve. Ordering by next_attempt_at (not
        enqueued_at) is what lets fresh rows overtake a parked backlog.
        """
        now = iso_now()

        def read(conn: Any) -> list[dict[str, Any]]:
            rows = conn.execute(
                "SELECT authorization_id, workspace_id, cost_microdollars, attempts"
                " FROM tr_home_settlement_outbox"
                " WHERE state = 'pending' AND next_attempt_at <= %s"
                " ORDER BY next_attempt_at"
                " LIMIT %s",
                (now, int(limit)),
                prepare=False,
            ).fetchall()
            return [
                {
                    "authorization_id": str(r[0]),
                    "workspace_id": str(r[1]),
                    "cost_microdollars": int(r[2]),
                    "attempts": int(r[3]),
                }
                for r in rows
            ]

        return self._run_transaction(read)

    def mark_home_settlement_forwarded(self, authorization_id: str) -> bool:
        """pending -> forwarded, decrementing the outstanding counter ONCE.

        The state flip is a conditional UPDATE and the counter decrement rides
        the same transaction, gated on that flip having hit exactly one row —
        so two drainers racing on one row produce one decrement, and the loser
        changes nothing. Returns whether THIS call did the work.
        """

        def mark(conn: Any) -> bool:
            row = conn.execute(
                "SELECT workspace_id, cost_microdollars FROM tr_home_settlement_outbox"
                " WHERE authorization_id = %s AND state = 'pending'",
                (authorization_id,),
                prepare=False,
            ).fetchone()
            if row is None:
                return False
            cursor = conn.execute(
                "UPDATE tr_home_settlement_outbox SET"
                "   state = 'forwarded', updated_at = CURRENT_TIMESTAMP"
                " WHERE authorization_id = %s AND state = 'pending'",
                (authorization_id,),
                prepare=False,
            )
            if cursor.rowcount != 1:
                return False
            self._adjust_deferred_outstanding_tx(conn, str(row[0]), -int(row[1]))
            return True

        return self._run_transaction(mark)

    def mark_home_settlement_dead_letter(self, authorization_id: str, *, reason: str) -> bool:
        """pending -> dead_letter, moving the amount out of the serving cap.

        The workspace's headroom is restored — one corruption-class row must
        not brick a workspace forever — while the debt stays VISIBLE in the
        dead_lettered column and in this row's preserved terms. Writing it
        off or replaying it is an explicit operator action, never automatic.
        """

        def mark(conn: Any) -> bool:
            row = conn.execute(
                "SELECT workspace_id, cost_microdollars FROM tr_home_settlement_outbox"
                " WHERE authorization_id = %s AND state = 'pending'",
                (authorization_id,),
                prepare=False,
            ).fetchone()
            if row is None:
                return False
            cursor = conn.execute(
                "UPDATE tr_home_settlement_outbox SET"
                "   state = 'dead_letter', last_error = %s,"
                "   updated_at = CURRENT_TIMESTAMP"
                " WHERE authorization_id = %s AND state = 'pending'",
                (reason[:500], authorization_id),
                prepare=False,
            )
            if cursor.rowcount != 1:
                return False
            conn.execute(
                "UPDATE tr_deferred_outstanding SET"
                "   outstanding = GREATEST(outstanding - %s, 0)"
                " , dead_lettered = dead_lettered + %s"
                " , updated_at = CURRENT_TIMESTAMP"
                " WHERE workspace_id = %s",
                (int(row[1]), int(row[1]), str(row[0])),
                prepare=False,
            )
            return True

        return self._run_transaction(mark)

    def bump_home_settlement_attempt(
        self, authorization_id: str, *, error: str, retry_in_seconds: int = 60
    ) -> None:
        next_attempt = (
            (dt.datetime.now(dt.UTC) + dt.timedelta(seconds=max(1, int(retry_in_seconds))))
            .isoformat()
            .replace("+00:00", "Z")
        )
        self._run_transaction(
            lambda conn: conn.execute(
                "UPDATE tr_home_settlement_outbox SET"
                "   attempts = attempts + 1, last_error = %s,"
                "   next_attempt_at = %s,"
                "   updated_at = CURRENT_TIMESTAMP"
                " WHERE authorization_id = %s AND state = 'pending'",
                (error[:500], next_attempt, authorization_id),
                prepare=False,
            )
        )

    def deferred_outstanding(self, workspace_id: str) -> dict[str, int]:
        """Read the counter. For operators and tests, never for admission —
        admission is the conditional UPDATE above."""

        def read(conn: Any) -> dict[str, int]:
            row = conn.execute(
                "SELECT outstanding, dead_lettered FROM tr_deferred_outstanding"
                " WHERE workspace_id = %s",
                (workspace_id,),
                prepare=False,
            ).fetchone()
            if row is None:
                return {"outstanding": 0, "dead_lettered": 0}
            return {"outstanding": int(row[0]), "dead_lettered": int(row[1])}

        return self._run_transaction(read)

    def _release_key_hold(
        self,
        key_hash: str,
        reserved_microdollars: int,
        *,
        usage_type: UsageType | str,
        window_amount: int,
    ) -> None:
        self._run_transaction(
            lambda conn: self._release_key_hold_tx(
                conn,
                key_hash,
                reserved_microdollars,
                usage_type=usage_type,
                window_amount=window_amount,
            )
        )

    def _release_key_hold_tx(
        self,
        conn: Any,
        key_hash: str,
        reserved_microdollars: int,
        *,
        usage_type: UsageType | str,
        window_amount: int,
        window_is_byok: bool | None = None,
    ) -> None:
        """Release + window-roll inside a CALLER's transaction.

        finalize_gateway_authorization must do this in the same transaction
        as the credit release, or a crash between them leaves the key hold
        stranded while the money moved.

        `usage_type` is the type the hold was RESERVED under; `window_is_byok`
        is whether the spend being rolled into the windows was BYOK. They
        differ on a mixed-candidate authorization: the hold is Credits-typed
        whenever any credit candidate existed, but the enclave may select a
        BYOK endpoint. Deriving both from one value used to skip the RELEASE
        for include_byok=false keys — stranding `reserved` forever — when
        what should be skipped is only the window contribution. Mutable
        current configuration must never decide whether a recorded hold is
        released.
        """
        floors = window_floors(utcnow())
        row = conn.execute(
            "SELECT include_byok FROM tr_key_limit WHERE key_hash = %s AND shard = 0",
            (key_hash,),
            prepare=False,
        ).fetchone()
        if row is None:
            return
        (include_byok,) = row
        if window_is_byok is None:
            window_is_byok = _is_byok(usage_type)
        if window_is_byok and not include_byok:
            # The hold (Credits-typed) still releases; only the spend's window
            # contribution is excluded, because the key excludes BYOK.
            window_amount = 0
        # GREATEST(...) floors the release at zero so a duplicate settle
        # cannot drive `reserved` negative and hand the key free headroom.
        # Window counters roll in the same statement so a settle is one
        # round trip; each window restarts when its start is NULL or older
        # than the current floor.
        conn.execute(
            "UPDATE tr_key_limit SET"
            "   reserved = GREATEST(reserved - %s, 0)"
            " , day_usage = CASE WHEN day_start IS NULL OR day_start < %s"
            "       THEN %s ELSE COALESCE(day_usage, 0) + %s END"
            " , day_start = CASE WHEN day_start IS NULL OR day_start < %s"
            "       THEN %s ELSE day_start END"
            " , week_usage = CASE WHEN week_start IS NULL OR week_start < %s"
            "       THEN %s ELSE COALESCE(week_usage, 0) + %s END"
            " , week_start = CASE WHEN week_start IS NULL OR week_start < %s"
            "       THEN %s ELSE week_start END"
            " , month_usage = CASE WHEN month_start IS NULL OR month_start < %s"
            "       THEN %s ELSE COALESCE(month_usage, 0) + %s END"
            " , month_start = CASE WHEN month_start IS NULL OR month_start < %s"
            "       THEN %s ELSE month_start END"
            " , updated_at = CURRENT_TIMESTAMP"
            " WHERE key_hash = %s AND shard = 0",
            (
                _int8_param(reserved_microdollars),
                floors["daily"],
                _int8_param(window_amount),
                _int8_param(window_amount),
                floors["daily"],
                floors["daily"],
                floors["weekly"],
                _int8_param(window_amount),
                _int8_param(window_amount),
                floors["weekly"],
                floors["weekly"],
                floors["monthly"],
                _int8_param(window_amount),
                _int8_param(window_amount),
                floors["monthly"],
                floors["monthly"],
                key_hash,
            ),
            prepare=False,
        )

    @staticmethod
    def _recorded_key_hold(conn: Any, authorization: GatewayAuthorization) -> int:
        """Honor frozen holds, including zero; retain legacy rollout behavior.

        Pre-deploy authorizations lack the field. Compute their release from
        current configuration in the settlement transaction, as before rollout.
        """
        if authorization.key_reserved_microdollars is not None:
            return authorization.frozen_key_hold_microdollars()
        row = conn.execute(
            "SELECT limit_micro, include_byok FROM tr_key_limit"
            " WHERE key_hash = %s AND shard = 0",
            (authorization.key_hash,),
            prepare=False,
        ).fetchone()
        # A removed cap must not strand a hold taken before rollout. Only
        # BYOK exclusion suppressed the legacy estimate-based release.
        if row is not None and _is_byok(authorization.usage_type) and not row[1]:
            return 0
        return max(0, int(authorization.estimated_microdollars))

    def supports_key_writes(self) -> bool:
        return True

    def workspace_owner_usernames(self, workspace_ids: list[str]) -> dict[str, str | None]:
        def batch(kind: str, ids: list[str]) -> dict[str, Any]:
            if not ids:
                return {}
            def read(conn: Any) -> dict[str, Any]:
                placeholders = ", ".join(["%s"] * len(ids))
                rows = conn.execute(
                    "SELECT id, body FROM tr_entities WHERE kind = %s AND id IN ("  # noqa: S608 — placeholders only
                    + placeholders + ")", (kind, *ids),
                ).fetchall()
                return {str(row[0]): json.loads(row[1]) if isinstance(row[1], str)
                        else dict(row[1]) for row in rows}
            return self._run_transaction(read)
        workspaces = batch("workspace", list(set(workspace_ids)))
        users = batch("user", list({w["owner_user_id"] for w in workspaces.values()}))
        return {wid: users.get(workspaces.get(wid, {}).get("owner_user_id"), {}).get("username")
                for wid in workspace_ids}

    def supports_user_credit_transfers(self) -> bool:
        # Recipient workspace lookups and username claims are not implemented yet.
        return False

    def update_key(
        self,
        key_hash: str,
        patch: dict[str, Any],
    ) -> ApiKey | None:
        def update(conn: Any) -> ApiKey | None:
            key = self._read_entity_tx(
                conn,
                "api_key",
                key_hash,
                ApiKey,
                for_update=True,
            )
            if key is None:
                return None
            apply_key_patch(key, patch)
            typed_limit_patch = bool(TYPED_LIMIT_PATCH_FIELDS & patch.keys())
            self._write_entity_tx(conn, "api_key", key.hash, key)
            if typed_limit_patch:
                self._write_key_limit_caps_tx(conn, key)
            return key

        return self._run_transaction(update)

    # BYOK -------------------------------------------------------------------

    def upsert_byok_provider(
        self,
        *,
        workspace_id: str,
        provider: str,
        secret_ref: str,
        key_hint: str | None,
        encrypted_secret: EncryptedSecretEnvelope | None = None,
    ) -> ByokProviderConfig:
        self._not_implemented("upsert_byok_provider")

    def list_byok_providers(self, workspace_id: str) -> list[ByokProviderConfig]:
        self._not_implemented("list_byok_providers")

    def get_byok_provider(
        self,
        workspace_id: str,
        provider: str,
    ) -> ByokProviderConfig | None:
        # Gateway-reachable (routes/internal/gateway.py `_get_byok_provider`),
        # so this MUST return rather than raise: a NotImplementedError here
        # 500s the whole authorize.
        #
        # A peer plane has no writer for this kind yet — upsert_byok_provider
        # is still unimplemented — so in practice this misses and the caller
        # drops BYOK endpoints from the candidate set.  That is the safe
        # direction (nothing is billed against a key we could not find), but
        # BYOK models stay unavailable on a peer until these configs are
        # replicated.  Kind and id match the GCP writer (storage_gcp_byok.py)
        # so replication drops straight in.
        return self._read_entity("byok", byok_id(workspace_id, provider), ByokProviderConfig)

    def delete_byok_provider(
        self,
        workspace_id: str,
        provider: str,
    ) -> bool:
        self._not_implemented("delete_byok_provider")

    # Custom models ----------------------------------------------------------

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
        self._not_implemented("create_custom_model")

    def list_custom_models_for_user(self, owner_user_id: str) -> list[CustomModel]:
        self._not_implemented("list_custom_models_for_user")

    def get_custom_model(self, model_id: str) -> CustomModel | None:
        # Gateway-reachable (gateway.py:223 authorize, :707
        # resolve-custom-model).  A miss yields a clean 404 "Custom model not
        # found" instead of a 500.  Both callers already apply
        # normalize_custom_model_id and the GCP writer stores under the
        # normalized id, so this deliberately does not normalize again — a
        # second pass would mask a caller that forgot.
        return self._read_entity("custom_model", model_id, CustomModel)

    def update_custom_model(
        self,
        model_id: str,
        *,
        owner_user_id: str,
        patch: dict[str, Any],
    ) -> CustomModel | None:
        self._not_implemented("update_custom_model")

    def delete_custom_model(
        self,
        model_id: str,
        *,
        owner_user_id: str,
    ) -> bool:
        self._not_implemented("delete_custom_model")

    # User-provided models ---------------------------------------------------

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
        self._not_implemented("create_user_model")

    def list_user_models_for_user(self, owner_user_id: str) -> list[UserProvidedModel]:
        self._not_implemented("list_user_models_for_user")

    def get_user_model(self, model_id: str) -> UserProvidedModel | None:
        return self._read_entity("user_provided_model", model_id, UserProvidedModel)

    def get_user_models_by_ids(
        self,
        model_ids: list[str],
    ) -> dict[str, UserProvidedModel]:
        unique_ids = list(
            dict.fromkeys(normalize_user_provided_model_id(model_id) for model_id in model_ids)
        )
        if not unique_ids:
            return {}

        def operation(conn: Any) -> dict[str, UserProvidedModel]:
            rows = conn.execute(
                "SELECT id, body FROM tr_entities WHERE kind = %s AND id = ANY(%s)",
                ("user_provided_model", unique_ids),
            ).fetchall()
            result: dict[str, UserProvidedModel] = {}
            known = {field.name for field in dataclasses.fields(UserProvidedModel)}
            for row in rows:
                raw = row[1]
                data = json.loads(raw) if isinstance(raw, str) else dict(raw)
                model = UserProvidedModel(
                    **{key: value for key, value in data.items() if key in known}
                )
                result[str(row[0])] = model
            return result

        return self._run_transaction(operation)

    def update_user_model(
        self,
        model_id: str,
        *,
        owner_user_id: str,
        patch: dict[str, Any],
    ) -> UserProvidedModel:
        self._not_implemented("update_user_model")

    def delete_user_model(self, model_id: str, *, owner_user_id: str) -> bool:
        self._not_implemented("delete_user_model")

    def set_user_model_online(
        self,
        model_id: str,
        *,
        owner_user_id: str,
        online: bool,
    ) -> UserProvidedModel:
        self._not_implemented("set_user_model_online")

    def record_user_model_heartbeat(
        self,
        model_id: str,
        *,
        expires_at: str,
    ) -> UserProvidedModel:
        self._not_implemented("record_user_model_heartbeat")

    def record_user_model_probe(
        self,
        model_id: str,
        *,
        status: str,
        checked_at: str,
    ) -> UserProvidedModel:
        self._not_implemented("record_user_model_probe")

    def record_user_model_dispatch_result(
        self,
        model_id: str,
        *,
        success: bool,
    ) -> UserProvidedModel:
        self._not_implemented("record_user_model_dispatch_result")

    def acquire_user_model_slot(
        self,
        model_id: str,
        authorization_id: str,
        *,
        limit: int,
        ttl_seconds: int,
    ) -> bool:
        self._not_implemented("acquire_user_model_slot")

    def release_user_model_slot(self, model_id: str, authorization_id: str) -> None:
        self._not_implemented("release_user_model_slot")

    def list_public_user_models(
        self,
        *,
        kind: str | None = None,
    ) -> list[UserProvidedModel]:
        self._not_implemented("list_public_user_models")

    # Broadcast destinations ------------------------------------------------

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
        self._not_implemented("create_broadcast_destination")

    def list_broadcast_destinations(self, workspace_id: str) -> list[BroadcastDestination]:
        # Gateway-reachable at TWO points inside authorize (gateway.py:368 on
        # the idempotent-replay branch, :616 on the main path).  :616 runs
        # AFTER reserve_key_limit / reserve / create_gateway_authorization have
        # committed, so raising here would strand a credit reservation on every
        # single request.  This must return a value, never raise.
        #
        # Written as a real query against the same two kinds the GCP writer
        # uses (storage_gcp_broadcast.py) rather than a bare `return []`, so
        # replicating these rows to a peer needs no change here.  Until then a
        # peer has no rows and gets [].
        def read(conn: Any) -> list[BroadcastDestination]:
            rows = conn.execute(
                "SELECT body FROM tr_entities "
                "WHERE kind = 'broadcast_destination_by_workspace' "
                "AND id LIKE %s ESCAPE '\\' "
                "ORDER BY id",
                (self._like_prefix(f"{workspace_id}#"),),
            ).fetchall()
            destinations: list[BroadcastDestination] = []
            for row in rows:
                raw = row[0]
                pointer = json.loads(raw) if isinstance(raw, str) else dict(raw)
                destination_id = str(pointer.get("destination_id") or "")
                if not destination_id:
                    continue
                destination = self._read_entity_tx(
                    conn, "broadcast_destination", destination_id, BroadcastDestination
                )
                if destination is None:
                    # Index row and entity are two separate writes, so a torn
                    # write leaves a dangling pointer.  Skip it: a half-written
                    # destination must not 500 an authorize that has already
                    # escrowed credits.
                    continue
                if getattr(destination, "workspace_id", workspace_id) != workspace_id:
                    # Defence in depth against a mis-keyed index row — never
                    # hand one workspace another workspace's destination.
                    continue
                destinations.append(destination)
            return destinations

        return self._run_transaction(read)

    def get_broadcast_destination(
        self,
        workspace_id: str,
        destination_id: str,
    ) -> BroadcastDestination | None:
        self._not_implemented("get_broadcast_destination")

    def update_broadcast_destination(
        self,
        workspace_id: str,
        destination_id: str,
        **patch: Any,
    ) -> BroadcastDestination | None:
        self._not_implemented("update_broadcast_destination")

    def delete_broadcast_destination(
        self,
        workspace_id: str,
        destination_id: str,
    ) -> bool:
        self._not_implemented("delete_broadcast_destination")

    def enqueue_broadcast_delivery(
        self,
        *,
        workspace_id: str,
        destination_id: str,
        generation_id: str,
        settle_body: dict[str, Any],
    ) -> BroadcastDeliveryJob:
        self._not_implemented("enqueue_broadcast_delivery")

    def due_broadcast_deliveries(self, *, limit: int = 100) -> list[BroadcastDeliveryJob]:
        self._not_implemented("due_broadcast_deliveries")

    def claim_broadcast_deliveries(
        self,
        *,
        limit: int = 100,
        lease_seconds: int = 60,
    ) -> list[BroadcastDeliveryJob]:
        self._not_implemented("claim_broadcast_deliveries")

    def mark_broadcast_delivery(
        self,
        job_id: str,
        *,
        success: bool,
        error: str | None = None,
        lease_owner: str | None = None,
    ) -> BroadcastDeliveryJob | None:
        self._not_implemented("mark_broadcast_delivery")

    # Asynchronous video jobs -----------------------------------------------

    def design_purchases(self) -> DesignJobs:
        return self.design_jobs

    def prepare_video_job(self, job: VideoJob) -> tuple[VideoJob, bool]:
        # Mirrors SpannerVideoJobs.prepare. Idempotent on BOTH keys: an
        # authorization that already has a job returns that job, and so does a
        # replayed job id. Returning (job, False) rather than creating a second
        # row is what stops one authorization submitting twice to a provider.
        def txn(conn: Any) -> tuple[VideoJob, bool]:
            pointer = self._read_entity_tx(
                conn, "video_job_by_authorization", job.authorization_id, dict, for_update=True
            )
            if pointer is not None:
                existing = self._read_entity_tx(
                    conn, "video_job", str(pointer.get("job_id", "")), VideoJob
                )
                if existing is not None:
                    return existing, False
            existing = self._read_entity_tx(conn, "video_job", job.id, VideoJob, for_update=True)
            if existing is not None:
                return existing, False
            job.next_poll_at = _iso_after_seconds(VIDEO_SUBMISSION_TIMEOUT_SECONDS)
            self._write_entity_tx(conn, "video_job", job.id, job)
            self._write_entity_tx(
                conn, "video_job_by_authorization", job.authorization_id, {"job_id": job.id}
            )
            self._write_entity_tx(
                conn,
                "video_job_due",
                _video_due_id(job),
                {"job_id": job.id, "next_poll_at": job.next_poll_at},
            )
            return job, True

        return self._run_transaction(txn)

    def get_video_job(self, job_id: str) -> VideoJob | None:
        return self._read_entity("video_job", job_id, VideoJob)

    def get_video_job_for_key(self, job_id: str, key_hash: str) -> VideoJob | None:
        # The key_hash check is the tenant boundary for the public video
        # endpoints: without it any caller who guesses a job id could read
        # another workspace's job.
        job = self.get_video_job(job_id)
        return job if job is not None and job.key_hash == key_hash else None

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
        def txn(conn: Any) -> VideoJob | None:
            job = self._read_entity_tx(conn, "video_job", job_id, VideoJob, for_update=True)
            if job is None:
                return None
            if job.provider_job_id and job.provider_job_id != provider_job_id:
                raise ValueError("video job was already queued with a different provider id")
            if job.provider_job_id and (
                job.provider != provider
                or job.endpoint_id != endpoint_id
                or job.provider_model != provider_model
                or job.quoted_microdollars != quoted_microdollars
            ):
                raise ValueError("video job was already queued with different route metadata")
            old_due = _video_due_id(job)
            job.provider_job_id = provider_job_id
            job.provider = provider
            job.endpoint_id = endpoint_id
            job.provider_model = provider_model
            job.quoted_microdollars = quoted_microdollars
            if job.status == "submitting":
                job.status = "pending"
            job.next_poll_at = _iso_after_seconds(poll_after_seconds)
            job.updated_at = iso_now()
            self._write_entity_tx(conn, "video_job", job.id, job)
            # Delete BEFORE writing the new pointer: when next_poll_at is
            # unchanged both ids are equal, and deleting second would remove
            # the row we just wrote and drop the job out of the queue forever.
            self._delete_entity_tx(conn, "video_job_due", old_due)
            self._write_entity_tx(
                conn,
                "video_job_due",
                _video_due_id(job),
                {"job_id": job.id, "next_poll_at": job.next_poll_at},
            )
            return job

        return self._run_transaction(txn)

    def claim_video_jobs(
        self,
        *,
        lease_owner: str,
        limit: int,
        lease_seconds: int,
        excluded_models: frozenset[str] = frozenset(),
    ) -> list[VideoJob]:
        # Lease claim. Correctness requirement: two pollers must never claim
        # the same job, or the provider is polled twice and a completion can be
        # billed twice. Each candidate is locked FOR UPDATE and re-checked with
        # the shared _is_due predicate INSIDE the transaction, so the loser of a
        # race observes the winner's lease and skips.
        now = iso_now()
        lease_until = _iso_after_seconds(lease_seconds)

        claimed: list[VideoJob] = []
        for pointer in self._list_entities("video_job_due", dict, limit=max(limit * 10, limit)):
            if len(claimed) >= limit:
                break
            # Ids sort as "<next_poll_at>#<job_id>", so the scan is in due
            # order and the first not-yet-due entry ends it.
            if str(pointer.get("next_poll_at", "")) > now:
                break
            candidate_id = str(pointer.get("job_id", ""))
            if not candidate_id:
                continue

            def claim(conn: Any, *, job_id: str = candidate_id) -> VideoJob | None:
                job = self._read_entity_tx(conn, "video_job", job_id, VideoJob, for_update=True)
                if job is None or not _is_due(job, now, excluded_models):
                    return None
                job.lease_owner = lease_owner
                job.leased_until = lease_until
                job.updated_at = now
                self._write_entity_tx(conn, "video_job", job.id, job)
                return job

            job = self._run_transaction(claim)
            if job is not None:
                claimed.append(job)
        return claimed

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
        def nothing_new(job: VideoJob) -> bool:
            return tells_nothing_new(
                job,
                status=status,
                lease_owner=lease_owner,
                provider_status=provider_status,
                generation_id=generation_id,
                error=error,
            )

        # Read without a lock first: callers that ask for one job at once must
        # not wait for one another. Inside, the same question is asked again,
        # since one of them may have written in between.
        if lease_owner is None:
            seen = self.get_video_job(job_id)
            if seen is not None and nothing_new(seen):
                return seen

        def txn(conn: Any) -> VideoJob | None:
            job = self._read_entity_tx(conn, "video_job", job_id, VideoJob, for_update=True)
            if job is None:
                return None
            if lease_owner is not None and job.lease_owner not in {None, lease_owner}:
                # Someone else holds the lease; report state, change nothing.
                return job
            if job.status in {"completed", "failed"}:
                # Terminal state is immutable except for repairing a missing
                # generation link after concurrent regional settlement. This is
                # monotonic and leaves polling/cleanup indexes unchanged.
                if (
                    job.status == "completed"
                    and status == "completed"
                    and generation_id
                    and not job.generation_id
                ):
                    job.generation_id = generation_id
                    job.updated_at = iso_now()
                    self._write_entity_tx(conn, "video_job", job.id, job)
                return job
            if nothing_new(job):
                return job
            old_due = _video_due_id(job)
            job.status = status
            job.provider_status = provider_status
            if generation_id:
                job.generation_id = generation_id
            job.last_error = error[:500] if error else None
            job.attempts += 1
            job.lease_owner = None
            job.leased_until = None
            job.updated_at = iso_now()
            if status in {"pending", "in_progress"}:
                job.next_poll_at = _iso_after_seconds(poll_after_seconds)
            elif status == "completed" and job.cleaned_at is None:
                if job.content_expires_at is None:
                    job.content_expires_at = _iso_after_seconds(VIDEO_CONTENT_RETENTION_SECONDS)
                job.next_poll_at = job.content_expires_at
            self._write_entity_tx(conn, "video_job", job.id, job)
            self._delete_entity_tx(conn, "video_job_due", old_due)
            if status in {"pending", "in_progress", "completed"} and job.cleaned_at is None:
                self._write_entity_tx(
                    conn,
                    "video_job_due",
                    _video_due_id(job),
                    {"job_id": job.id, "next_poll_at": job.next_poll_at},
                )
            return job

        return self._run_transaction(txn)

    def mark_video_job_cleaned(self, job_id: str) -> VideoJob | None:
        def txn(conn: Any) -> VideoJob | None:
            job = self._read_entity_tx(conn, "video_job", job_id, VideoJob, for_update=True)
            if job is None:
                return None
            if job.cleaned_at is None:
                old_due = _video_due_id(job)
                job.cleaned_at = iso_now()
                job.updated_at = job.cleaned_at
                job.lease_owner = None
                job.leased_until = None
                self._write_entity_tx(conn, "video_job", job.id, job)
                self._delete_entity_tx(conn, "video_job_due", old_due)
            return job

        return self._run_transaction(txn)

    # Credit ledger ----------------------------------------------------------

    def get_credit_account(self, workspace_id: str) -> CreditAccount | None:
        return self._read_entity("credit", workspace_id, CreditAccount)

    @staticmethod
    def _insert_credit_trust_event_tx(
        conn: Any,
        *,
        workspace_id: str,
        event_id: str,
        amount_microdollars: int,
        provenance: CreditProvenance,
        recorded_at: dt.datetime,
        payment_amount_microdollars: int | None = None,
        currency: str | None = None,
    ) -> bool:
        event = payment_or_grant_event(
            workspace_id,
            event_id,
            amount_microdollars,
            provenance,
            recorded_at=recorded_at,
            payment_amount_microdollars=payment_amount_microdollars,
            currency=currency,
        )
        if event.provider == "lightning" and event_id != "lightning:" + str(event.original_payment_ref):
            raise ValueError("Lightning payment requires its canonical event ID")
        # No caller writes lightning provenance any more; the rows that exist
        # are history. The retired bridge bound each globally unique payment
        # hash to one workspace before this transaction, and that binding is
        # what made the per-workspace ON CONFLICT (workspace_id, event_id)
        # below globally unique for lightning:<hash>. A future writer of
        # lightning provenance must restore a global binding first. (PGAdapter
        # cannot use the nullable payment index as an ON CONFLICT target.)
        # Gifts always insert the global gift_card:<PI> marker first in this
        # same transaction. The unique payment index still rejects conflicting
        # provenance, but PGAdapter cannot use it as a conflict target.
        conflict_clause = (
            "ON CONFLICT (provider, original_payment_ref, kind) DO NOTHING"
            if event.kind == "payment" and event.provider != "lightning" and provenance.source != "gift_card"
            else "ON CONFLICT (workspace_id, event_id) DO NOTHING"
        )
        # The only interpolated fragment is selected from the two fixed conflict
        # clauses above; every event value remains bound as a parameter.
        cursor = conn.execute(
            "INSERT INTO tr_trust_event "  # noqa: S608 - fixed conflict clauses.
            "(workspace_id, event_id, kind, provider, "
            "amount_micro, original_payment_ref, adverse_ref, occurred_at, recorded_at, "
            "payment_amount_micro, currency, credited_micro, recovered_micro, "
            "provider_subtype, lifecycle_status, cumulative_refunded, recovery_target, "
            "debit_status, unrecovered_micro, provider_ordering_watermark) VALUES ("
            "%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, "
            "%s, %s, %s, %s) "
            + conflict_clause,
            # psycopg otherwise sends tiny monetary values as int2. PGAdapter
            # cannot consistently infer that type; ledger integers are bigint.
            tuple(psycopg.types.numeric.Int8(value) if type(value) is int else value
                  for value in dataclasses.astuple(event)),
        )
        return cursor.rowcount == 1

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
        def credit(conn: Any) -> bool:
            # Serialize eligibility with the grant and ownership/deletion updates.
            # Omitted by existing payment callers to preserve their semantics.
            if required_owner_user_id is not None:
                workspace = self._read_entity_tx(conn, "workspace", workspace_id, Workspace, for_update=True)
                if (workspace is None or workspace.deleted
                        or workspace.owner_user_id != required_owner_user_id):
                    raise ValueError("credit_workspace_owner_mismatch")
            marker_body: dict[str, Any] = {
                "created_at": iso_now(),
                "workspace_id": workspace_id,
            }
            if provenance.external_ref:
                # Lets a later backfill derive credit evidence locally (P1
                # review, finding 6); mirrors the Spanner marker body.
                marker_body["provider"] = provenance.provider
                marker_body["payment_intent"] = provenance.external_ref
            won = self._insert_entity_once_tx(conn, "stripe_event", event_id, marker_body)
            if not won:
                return False
            trust_event_inserted = self._insert_credit_trust_event_tx(
                conn,
                workspace_id=workspace_id,
                event_id=event_id,
                amount_microdollars=amount_microdollars,
                provenance=provenance,
                recorded_at=dt.datetime.now(dt.UTC),
                payment_amount_microdollars=payment_amount_microdollars,
                currency=currency,
            )
            if not trust_event_inserted:
                # A payment fact for this provider and PaymentIntent already
                # exists under another event id. Its own stripe_event marker
                # decides: present means a live credit already happened (replay,
                # nothing credited); absent means a scan wrote the fact before
                # this webhook and the money was never credited -- credit exactly
                # once and mark the fact's event id so later events replay.
                existing = (
                    conn.execute(
                        "SELECT event_id FROM tr_trust_event WHERE provider=%s "
                        "AND kind='payment' AND original_payment_ref=%s",
                        (provenance.provider, provenance.external_ref),
                    ).fetchone()
                    if provenance.provider in {"stripe", "paypal", "adyen", "x402"}
                    and provenance.external_ref
                    else None
                )
                if existing is None:
                    return False
                fact_event_id = str(existing[0])
                if self._read_entity_tx(conn, "stripe_event", fact_event_id, dict) is not None:
                    return False
                safe_log(
                    log,
                    logging.WARNING,
                    "credit.uncredited_trust_fact_credited provider=%s payment_ref=%s "
                    "fact_event_id=%s event_id=%s",
                    provenance.provider,
                    provenance.external_ref,
                    fact_event_id,
                    event_id,
                )
                self._insert_entity_once_tx(
                    conn,
                    "stripe_event",
                    fact_event_id,
                    {
                        "created_at": iso_now(),
                        "workspace_id": workspace_id,
                        "credited_by_event_id": event_id,
                    },
                )
            self._credit_workspace_balance_tx(
                conn,
                workspace_id,
                int(amount_microdollars),
            )
            if lifetime_topup_user_id is not None:
                conn.execute(
                    "INSERT INTO tr_user_lifetime_topup "
                    "(user_id, total_microdollars, updated_at) "
                    "VALUES (%s, %s, CURRENT_TIMESTAMP) "
                    "ON CONFLICT (user_id) DO UPDATE SET "
                    "total_microdollars = "
                    "tr_user_lifetime_topup.total_microdollars + EXCLUDED.total_microdollars, "
                    "updated_at = CURRENT_TIMESTAMP",
                    (lifetime_topup_user_id, int(amount_microdollars)),
                )
            from trusted_router.provider_trust_postgres import drain_provider_inbox_tx

            drain_provider_inbox_tx(self, conn, provenance.provider, provenance.external_ref)
            return True

        return self._run_transaction(credit)

    def list_workspace_trust_events(self, workspace_id: str, *, limit: int) -> list[TrustEvent]:
        def read(conn: Any) -> list[TrustEvent]:
            rows = conn.execute(
                "SELECT " + self._trust_event_select() + " FROM tr_trust_event "  # noqa: S608
                "WHERE workspace_id = %s LIMIT %s",
                (workspace_id, limit),
            ).fetchall()
            return [self._trust_event_from_row(row) for row in rows]

        return self._run_transaction(read)

    def credit_event_recorded(self, event_id: str) -> bool:
        return self._read_entity("stripe_event", event_id, dict) is not None

    def credit_workspace_once(
        self,
        workspace_id: str,
        amount_microdollars: int,
        event_id: str,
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

    @staticmethod
    def _trust_event_from_row(row: Any) -> TrustEvent:
        values = list(row)
        for index in (7, 8):
            if isinstance(values[index], str):
                values[index] = dt.datetime.fromisoformat(values[index].replace("Z", "+00:00"))
        return TrustEvent(*values)

    @staticmethod
    def _trust_event_select() -> str:
        return (
            "workspace_id, event_id, kind, provider, amount_micro, "
            "original_payment_ref, adverse_ref, occurred_at, recorded_at, "
            "payment_amount_micro, currency, credited_micro, recovered_micro, "
            "provider_subtype, lifecycle_status, cumulative_refunded, "
            "recovery_target, debit_status, unrecovered_micro, "
            "provider_ordering_watermark"
        )

    def _latch_for_fraud_tx(self, conn: Any, workspace_id: str) -> None:
        """Set the write-once fraud latch on every active shard that lacks it."""

        account = self._read_entity_tx(conn, "credit", workspace_id, CreditAccount)
        if account is None:
            raise RuntimeError("payment fact has no credit account")
        # Locked in shard order, as every writer of these rows locks them.
        rows = conn.execute(
            "SELECT shard, trust_latched_at FROM tr_credit_balance "
            "WHERE workspace_id = %s ORDER BY shard FOR UPDATE",
            (workspace_id,),
        ).fetchall()
        active = set(range(credit_shard_count(account)))
        if not active <= {int(row[0]) for row in rows}:
            raise RuntimeError("configured tr_credit_balance shard set is incomplete")
        if all(row[1] is not None for row in rows):
            # Providers repeat an observation many times; only the first writes.
            return
        conn.execute(
            "UPDATE tr_credit_balance SET trust_latched_at = CURRENT_TIMESTAMP, "
            "updated_at = CURRENT_TIMESTAMP "
            "WHERE workspace_id = %s AND trust_latched_at IS NULL",
            (workspace_id,),
        )

    def record_adverse_trust_event(self, event: AdverseTrustEvent) -> AdverseTrustResult:
        return self._record_adverse_trust_event(event)

    def _record_adverse_trust_event(
        self, event: AdverseTrustEvent, *, _connection: Any | None = None,
    ) -> AdverseTrustResult:
        validate_adverse_event(event)

        def apply(conn: Any) -> AdverseTrustResult:
            payment_row = conn.execute(
                "SELECT " + self._trust_event_select() + " FROM tr_trust_event "  # noqa: S608 - fixed columns.
                "WHERE provider = %s AND kind = 'payment' "
                "AND original_payment_ref = %s FOR UPDATE",
                (event.provider, event.original_payment_ref),
                prepare=False,
            ).fetchone()
            if payment_row is None:
                from trusted_router.services.provider_trust import provider_inbox_key

                conn.execute(
                    "INSERT INTO tr_trust_inbox "
                    "(provider, adverse_ref, payload, received_at) "
                    "VALUES (%s, %s, %s, CURRENT_TIMESTAMP) "
                    "ON CONFLICT (provider, adverse_ref) DO NOTHING",
                    (event.provider, provider_inbox_key(event), adverse_event_payload(event)),
                    prepare=False,
                )
                return AdverseTrustResult("inbox", provider=event.provider)
            payment = self._trust_event_from_row(payment_row)
            existing_row = conn.execute(
                "SELECT " + self._trust_event_select() + " FROM tr_trust_event "  # noqa: S608 - fixed columns.
                "WHERE provider = %s AND adverse_ref = %s FOR UPDATE",
                (event.provider, event.adverse_ref),
                prepare=False,
            ).fetchone()
            existing = self._trust_event_from_row(existing_row) if existing_row else None
            if existing is not None and existing.kind != event.kind:
                return AdverseTrustResult(
                    "illegal", workspace_id=payment.workspace_id, provider=event.provider
                )
            if adverse_event_latches(event):
                # Before the transition is classified: a stale or repeated
                # observation is evidence too.
                self._latch_for_fraud_tx(conn, payment.workspace_id)
            outcome = adverse_transition_outcome(
                kind=event.kind,
                old_status=existing.lifecycle_status if existing else None,
                old_watermark=existing.provider_ordering_watermark if existing else None,
                new_status=event.lifecycle_status,
                new_watermark=event.provider_ordering_watermark,
            )
            if (
                outcome == "replay"
                and existing is not None
                and adverse_restamp_wins(existing.provider_ordering_watermark, event)
            ):
                # Same status, later Stripe Event: converge the Event-derived
                # stamps to the max-watermark Event without moving money, so
                # the history converter (which picks the same Event) matches.
                conn.execute(
                    "UPDATE tr_trust_event SET occurred_at = %s, provider_subtype = %s, "
                    "provider_ordering_watermark = %s "
                    "WHERE workspace_id = %s AND event_id = %s",
                    (
                        event.occurred_at,
                        event.provider_subtype,
                        event.provider_ordering_watermark,
                        payment.workspace_id,
                        existing.event_id,
                    ),
                )
            if outcome != "applied":
                return AdverseTrustResult(
                    outcome,
                    payment.workspace_id,
                    int(payment.recovery_target or 0),
                    int(payment.recovered_micro or 0),
                    int(payment.unrecovered_micro or 0),
                    event.provider,
                )
            if existing is None:
                conn.execute(
                    "INSERT INTO tr_trust_event "
                    "(workspace_id, event_id, kind, provider, amount_micro, "
                    "original_payment_ref, adverse_ref, occurred_at, recorded_at, "
                    "payment_amount_micro, currency, credited_micro, provider_subtype, "
                    "lifecycle_status, provider_ordering_watermark) VALUES ("
                    "%s, %s, %s, %s, %s, %s, %s, %s, CURRENT_TIMESTAMP, %s, %s, "
                    "%s, %s, %s, %s) ON CONFLICT (provider, adverse_ref, kind) DO NOTHING",
                    (
                        payment.workspace_id,
                        event.event_id,
                        event.kind,
                        event.provider,
                        event.amount_micro,
                        event.original_payment_ref,
                        event.adverse_ref,
                        event.occurred_at,
                        payment.payment_amount_micro,
                        payment.currency,
                        payment.credited_micro,
                        event.provider_subtype,
                        event.lifecycle_status,
                        event.provider_ordering_watermark,
                    ),
                    prepare=False,
                )
                adverse_event_id = event.event_id
            else:
                conn.execute(
                    "UPDATE tr_trust_event SET amount_micro = %s, occurred_at = %s, "
                    "recorded_at = CURRENT_TIMESTAMP, provider_subtype = %s, "
                    "lifecycle_status = %s, provider_ordering_watermark = %s "
                    "WHERE workspace_id = %s AND event_id = %s",
                    (
                        event.amount_micro,
                        event.occurred_at,
                        event.provider_subtype,
                        event.lifecycle_status,
                        event.provider_ordering_watermark,
                        payment.workspace_id,
                        existing.event_id,
                    ),
                )
                adverse_event_id = existing.event_id
            balance_rows = conn.execute(
                "SELECT shard, total_credits, total_usage, reserved, "
                "billing_pause_causes FROM tr_credit_balance "
                "WHERE workspace_id = %s ORDER BY shard FOR UPDATE",
                (payment.workspace_id,),
                prepare=False,
            ).fetchall()
            adverse_rows = conn.execute(
                "SELECT " + self._trust_event_select() + " FROM tr_trust_event "  # noqa: S608 - fixed columns.
                "WHERE workspace_id = %s AND provider = %s "
                "AND original_payment_ref = %s AND kind != 'payment'",
                (payment.workspace_id, payment.provider, payment.original_payment_ref),
                prepare=False,
            ).fetchall()
            target, net_refunded = payment_recovery_target(
                payment, (self._trust_event_from_row(row) for row in adverse_rows)
            )
            recovered = int(payment.recovered_micro or 0)
            unrecovered = int(payment.unrecovered_micro or 0)
            old_target = int(payment.recovery_target or 0)
            if old_target != recovered + unrecovered:
                raise RuntimeError("payment recovery invariant violated")
            delta = target - old_target
            if delta > 0:
                remaining = delta
                for shard, credits, usage, reserved, _causes in balance_rows:
                    take = min(remaining, max(0, int(credits) - int(usage) - int(reserved)))
                    if take:
                        changed = conn.execute(
                            "UPDATE tr_credit_balance SET total_credits = total_credits - %s, "
                            "updated_at = CURRENT_TIMESTAMP "
                            "WHERE workspace_id = %s AND shard = %s "
                            "AND total_credits - total_usage - reserved >= %s",
                            (take, payment.workspace_id, shard, take),
                        )
                        if changed.rowcount != 1:
                            raise RuntimeError("principal recovery debit guard lost")
                        recovered += take
                        remaining -= take
                    if remaining == 0:
                        break
                unrecovered += remaining
            elif delta < 0:
                decrease = -delta
                canceled = min(decrease, unrecovered)
                unrecovered -= canceled
                restore = min(decrease - canceled, recovered)
                recovered -= restore
                for shard, amount in enumerate(distribute_credit_amount(restore, len(balance_rows))):
                    if amount:
                        conn.execute(
                            "UPDATE tr_credit_balance SET total_credits = total_credits + %s, "
                            "updated_at = CURRENT_TIMESTAMP "
                            "WHERE workspace_id = %s AND shard = %s",
                            (amount, payment.workspace_id, shard),
                        )
            debit_status = (
                "debited"
                if unrecovered == 0
                else ("unrecovered" if recovered == 0 else "partial")
            )
            conn.execute(
                "UPDATE tr_trust_event SET recovered_micro = %s, unrecovered_micro = %s, "
                "recovery_target = %s, cumulative_refunded = %s, debit_status = %s "
                "WHERE workspace_id = %s AND event_id = %s",
                (
                    recovered,
                    unrecovered,
                    target,
                    net_refunded,
                    debit_status,
                    payment.workspace_id,
                    payment.event_id,
                ),
            )
            conn.execute(
                "UPDATE tr_trust_event SET recovery_target = %s, cumulative_refunded = %s, "
                "debit_status = %s, unrecovered_micro = %s "
                "WHERE workspace_id = %s AND event_id = %s",
                (
                    target,
                    net_refunded,
                    debit_status,
                    unrecovered,
                    payment.workspace_id,
                    adverse_event_id,
                ),
            )
            # The pause is the workspace's, the claim one payment's: a payment
            # that owes nothing must not lift the pause another payment holds.
            owing = unrecovered > 0 or conn.execute(
                "SELECT 1 FROM tr_trust_event WHERE workspace_id = %s "
                "AND kind = 'payment' AND unrecovered_micro > 0 LIMIT 1",
                (payment.workspace_id,),
            ).fetchone() is not None
            causes = set()
            if balance_rows:
                raw_causes = balance_rows[0][4]
                if isinstance(raw_causes, str):
                    causes = set(json.loads(raw_causes or "[]"))
                elif raw_causes:
                    causes = set(raw_causes)
            before = set(causes)
            if owing:
                causes.add("principal_recovery")
            else:
                causes.discard("principal_recovery")
            if causes != before:
                causes = set(shard_pause_causes(causes))
                conn.execute(
                    "UPDATE tr_credit_balance SET billing_pause_causes = %s::jsonb, "
                    "pause_epoch = COALESCE(pause_epoch, 0) + 1, updated_at = CURRENT_TIMESTAMP "
                    "WHERE workspace_id = %s",
                    (json.dumps(sorted(causes)), payment.workspace_id),
                )
                workspace = self._read_entity_tx(
                    conn, "workspace", payment.workspace_id, Workspace, for_update=True
                )
                if workspace is not None:
                    workspace.billing_pause_causes = document_pause_causes(
                        causes, workspace.billing_pause_causes
                    )
                    workspace.billing_paused = bool(workspace.billing_pause_causes)
                    workspace.billing_pause_reason = (
                        "principal_recovery" if owing else ""
                    )
                    self._write_entity_tx(conn, "workspace", workspace.id, workspace)
            return AdverseTrustResult(
                "applied",
                payment.workspace_id,
                target,
                recovered,
                unrecovered,
                event.provider,
            )

        # Inbox replay is part of the payment's transaction; never acknowledge
        # a separately committed fact or alert before that transaction commits.
        if _connection is not None:
            return apply(_connection)
        result = self._run_transaction(apply)
        if result.unrecovered_micro > 0 and result.workspace_id is not None:
            from trusted_router.services.trust_recovery import (
                alert_unrecovered_principal,
            )

            alert_unrecovered_principal(result, self)
        return result

    def list_stale_trust_inbox(
        self, *, older_than: dt.datetime
    ) -> tuple[TrustInboxRow, ...]:
        with self._pool.connection() as conn:
            rows = conn.execute(
                "SELECT provider, adverse_ref, payload, received_at "
                "FROM tr_trust_inbox WHERE received_at < %s "
                "AND NOT EXISTS (SELECT 1 FROM tr_entities WHERE kind='trust_inbox_resolution' "
                "AND id=(tr_trust_inbox.provider || ':' || tr_trust_inbox.adverse_ref)) "
                "ORDER BY received_at, provider, adverse_ref",
                (older_than,),
                prepare=False,
            ).fetchall()
        return tuple(
            TrustInboxRow(
                str(row[0]),
                str(row[1]),
                str(row[2]),
                row[3]
                if isinstance(row[3], dt.datetime)
                else dt.datetime.fromisoformat(str(row[3]).replace("Z", "+00:00")),
            )
            for row in rows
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
        conn: Any,
        workspace_id: str,
        amount_microdollars: int,
    ) -> None:
        account = self._read_entity_tx(conn, "credit", workspace_id, CreditAccount)
        if account is None:
            raise ValueError("credit_account_not_found")
        deltas = distribute_credit_amount(
            int(amount_microdollars),
            credit_shard_count(account),
        )
        for shard, delta in enumerate(deltas):
            cursor = conn.execute(
                "UPDATE tr_credit_balance "
                "SET total_credits = total_credits + %s::bigint, "
                "source_updated_at = CURRENT_TIMESTAMP, "
                "updated_at = CURRENT_TIMESTAMP "
                "WHERE workspace_id = %s AND shard = %s",
                (_int8_param(delta), workspace_id, shard),
                prepare=False,
            )
            if cursor.rowcount != 1:
                raise ValueError("credit_balance_shard_missing")

    @staticmethod
    def _ensure_earnings_account_tx(conn: Any, user_id: str) -> None:
        """Seed separately because PGAdapter cannot execute our conflict increment."""

        conn.execute(
            "INSERT INTO tr_earnings_balance "
            "(user_id, shard, total_earned, total_transferred, updated_at) "
            "VALUES (%s, 0, 0, 0, CURRENT_TIMESTAMP) "
            "ON CONFLICT (user_id, shard) DO NOTHING",
            (user_id,),
            prepare=False,
        )

    @staticmethod
    def _reserve_earnings_balance_tx(
        conn: Any,
        user_id: str,
        amount_microdollars: int,
    ) -> bool:
        """Check under lock; PGAdapter errors on a zero-row guarded update."""

        row = conn.execute(
            "SELECT total_earned, total_transferred FROM tr_earnings_balance "
            "WHERE user_id = %s AND shard = 0 FOR UPDATE",
            (user_id,),
            prepare=False,
        ).fetchone()
        if row is None or int(row[0]) - int(row[1]) < amount_microdollars:
            return False
        cursor = conn.execute(
            "UPDATE tr_earnings_balance "
            "SET total_transferred = total_transferred + %s, "
            "updated_at = CURRENT_TIMESTAMP "
            "WHERE user_id = %s AND shard = 0",
            (_int8_param(amount_microdollars), user_id),
            prepare=False,
        )
        if cursor.rowcount != 1:
            raise RuntimeError("earnings account disappeared during reservation")
        return True

    @staticmethod
    def _release_earnings_balance_tx(
        conn: Any,
        user_id: str,
        amount_microdollars: int,
    ) -> bool:
        row = conn.execute(
            "SELECT total_transferred FROM tr_earnings_balance "
            "WHERE user_id = %s AND shard = 0 FOR UPDATE",
            (user_id,),
            prepare=False,
        ).fetchone()
        if row is None or int(row[0]) < amount_microdollars:
            return False
        cursor = conn.execute(
            "UPDATE tr_earnings_balance "
            "SET total_transferred = total_transferred - %s, "
            "updated_at = CURRENT_TIMESTAMP "
            "WHERE user_id = %s AND shard = 0",
            (_int8_param(amount_microdollars), user_id),
            prepare=False,
        )
        if cursor.rowcount != 1:
            raise RuntimeError("earnings account disappeared during release")
        return True

    @staticmethod
    def _insert_credit_movement_tx(conn: Any, movement: CreditMovement) -> None:
        conn.execute(
            "INSERT INTO tr_credit_movement "
            "(account_id, movement_id, kind, amount_microdollars, "
            "counterparty_account_id, custom_model_id, authorization_id, created_at) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
            (
                movement.account_id,
                movement.movement_id,
                movement.kind,
                _int8_param(movement.amount_microdollars),
                movement.counterparty_account_id,
                movement.custom_model_id,
                movement.authorization_id,
                _parse_timestamp(movement.created_at),
            ),
            prepare=False,
        )

    @staticmethod
    def _pool_counters_tx(
        conn: Any, workspace_id: str, key_hash: str, shards: list[int],
    ) -> list[pool_budget.Counter]:
        """Lock, in shard order, and read the key's counter rows ``shards``."""
        rows = conn.execute(
            "SELECT shard, limit_micro, usage, byok_usage, reserved, include_byok, "
            "day_start, day_usage, week_start, week_usage, month_start, month_usage "
            "FROM tr_key_limit WHERE workspace_id = %s AND key_hash = %s "
            "AND shard = ANY(%s) ORDER BY shard FOR UPDATE",
            (workspace_id, key_hash, shards),
        ).fetchall()
        return [pool_budget.Counter.from_row(row) for row in rows]

    @staticmethod
    def _write_pool_counters_tx(
        conn: Any, workspace_id: str, key_hash: str,
        rows: list[pool_budget.Counter], shards: set[int],
    ) -> None:
        """Write back usage and window usage only: a Pool order is booked as
        usage, never as ``reserved`` (pool_budget)."""
        for row in rows:
            if row.shard not in shards:
                continue
            windows: list[Any] = []
            for name in pool_budget.WINDOWS:
                start, used = row.windows[name]
                windows.extend((start, _int8_param(used)))
            if conn.execute(
                "UPDATE tr_key_limit SET usage = %s, day_start = %s, day_usage = %s, "
                "week_start = %s, week_usage = %s, month_start = %s, month_usage = %s, "
                "updated_at = CURRENT_TIMESTAMP "
                "WHERE workspace_id = %s AND key_hash = %s AND shard = %s",
                (_int8_param(row.usage), *windows, workspace_id, key_hash, row.shard),
                prepare=False,
            ).rowcount != 1:
                raise RuntimeError("lost Pool key counter")

    def settle_pool_key(
        self, workspace_id: str, key_hash: str, event_id: str, held: int, actual: int,
    ) -> None:
        def finish(conn: Any) -> None:
            # Decoded once, as stored, without the coercion _read_entity_tx
            # applies: a damaged body (a number, a list, a JSON string) must
            # reach pending, which names it.
            row = conn.execute(
                "SELECT body::text FROM tr_entities WHERE kind = %s AND id = %s FOR UPDATE",
                ("stripe_event", event_id),
            ).fetchone()
            marker: Any = None if row is None else json.loads(row[0])
            budget = pool_budget.pending(marker, workspace_id, key_hash, held, actual)
            if budget is None:
                return
            # Postgres deletes the typed rows with the key. Never recreate them:
            # a missing row is logged and skipped by settle.
            shards = pool_budget.settle_shards(
                self._read_entity_tx(conn, "api_key", key_hash, ApiKey, for_update=True),
                budget, held, actual,
            )
            if shards:
                rows = self._pool_counters_tx(conn, workspace_id, key_hash, shards)
                changed = pool_budget.settle(rows, budget, held, actual)
                self._write_pool_counters_tx(conn, workspace_id, key_hash, rows, changed)
            budget["actual"] = actual
            self._write_entity_tx(conn, "stripe_event", event_id, marker)

        self._run_transaction(finish)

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

        def debit(conn: Any) -> str:
            created_at = iso_now()
            won = self._insert_entity_once_tx(
                conn,
                "stripe_event",
                event_id,
                {"created_at": created_at, "workspace_id": workspace_id},
            )
            if not won:
                # The id is taken. A remembered refusal answers "refused" for
                # ever; any other marker belongs to a completed operation.
                existing = self._read_entity_tx(conn, "stripe_event", event_id, dict)
                if existing is None:  # pragma: no cover - database invariant
                    raise StoreConflict("guarded debit lost the marker it conflicted with")
                return "refused" if existing.get("outcome") == "refused" else "duplicate"
            cursor = conn.execute(
                "UPDATE tr_credit_balance "
                "SET total_credits = total_credits - %s, "
                "updated_at = CURRENT_TIMESTAMP "
                "WHERE workspace_id = %s AND shard = 0 "
                "AND (total_credits - total_usage - reserved) >= %s",
                (amount, workspace_id, amount),
            )
            if cursor.rowcount != 1:
                if remember_refusal:
                    # Keep the marker this transaction just won and say what it
                    # stands for, in the same transaction as the balance check.
                    self._write_entity_tx(
                        conn,
                        "stripe_event",
                        event_id,
                        {
                            "created_at": created_at,
                            "workspace_id": workspace_id,
                            "outcome": "refused",
                        },
                    )
                    return "refused"
                self._delete_entity_tx(conn, "stripe_event", event_id)
                return "insufficient"
            if pool_key_hash is not None:
                # After the credit row, as every transaction that takes both.
                budget = self._hold_pool_key_tx(conn, workspace_id, pool_key_hash, amount)
                self._write_entity_tx(conn, "stripe_event", event_id, {
                    "created_at": created_at, "workspace_id": workspace_id, "pool_budget": budget,
                })
            self._insert_credit_movement_tx(
                conn,
                CreditMovement(
                    account_id=workspace_id,
                    movement_id=event_id,
                    kind=kind,
                    amount_microdollars=-amount,
                    custom_model_id=custom_model_id,
                    authorization_id=authorization_id,
                ),
            )
            return "accepted"

        try:
            return str(self._run_transaction(debit))
        except pool_budget.KeyRefused:
            # The debit rolled back with the key hold; remember the refusal.
            return str(self._run_transaction(
                lambda conn: self._remember_refusal_tx(conn, workspace_id, event_id)
            ))

    def _hold_pool_key_tx(
        self, conn: Any, workspace_id: str, key_hash: str, amount: int,
    ) -> dict[str, Any]:
        """Book a Pool order to its key in the debit's transaction.

        Returns the budget the hold marker remembers, or raises KeyRefused to
        roll the debit back.
        """
        key = self._read_entity_tx(conn, "api_key", key_hash, ApiKey, for_update=True)
        needed = pool_budget.counters_needed(key, workspace_id, key_hash)
        rows = (
            self._pool_counters_tx(conn, workspace_id, key_hash, list(range(needed)))
            if needed else []
        )
        budget = pool_budget.reserve(key, rows, workspace_id, key_hash, amount, pool_budget.clock())
        if budget is None:
            raise pool_budget.KeyRefused
        self._write_pool_counters_tx(
            conn, workspace_id, key_hash, rows, set(pool_budget.part_shards(budget)),
        )
        return budget

    def _remember_refusal_tx(self, conn: Any, workspace_id: str, event_id: str) -> str:
        """Record a refused guarded debit unless the id already has an answer."""
        if self._insert_entity_once_tx(
            conn,
            "stripe_event",
            event_id,
            {"created_at": iso_now(), "workspace_id": workspace_id, "outcome": "refused"},
        ):
            return "refused"
        existing = self._read_entity_tx(conn, "stripe_event", event_id, dict)
        if existing is None:  # pragma: no cover - database invariant
            raise StoreConflict("guarded debit lost the marker it conflicted with")
        return "refused" if existing.get("outcome") == "refused" else "duplicate"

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

        def credit(conn: Any) -> bool:
            won = self._insert_entity_once_tx(
                conn,
                "stripe_event",
                event_id,
                {"created_at": iso_now(), "user_id": user_id},
            )
            if not won:
                return False
            self._ensure_earnings_account_tx(conn, user_id)
            cursor = conn.execute(
                "UPDATE tr_earnings_balance "
                "SET total_earned = total_earned + %s, updated_at = CURRENT_TIMESTAMP "
                "WHERE user_id = %s AND shard = 0",
                (_int8_param(amount), user_id),
                prepare=False,
            )
            if cursor.rowcount != 1:
                raise RuntimeError("earnings account disappeared during credit")
            self._insert_credit_movement_tx(
                conn,
                CreditMovement(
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
                        else custom_model_markup_authorization_id_from_payout_event_id(event_id)
                        if is_custom_markup
                        else user_model_authorization_id_from_payout_event_id(event_id)
                    ),
                ),
            )
            return True

        return self._run_transaction(credit)

    def transfer_earnings_to_workspace(
        self,
        user_id: str,
        workspace_id: str,
        amount_microdollars: int,
        event_id: str,
    ) -> str:
        amount = self._positive_money_amount(amount_microdollars)
        user_account_id = f"user:{user_id}"

        def transfer(conn: Any) -> str:
            won = self._insert_entity_once_tx(
                conn,
                "stripe_event",
                event_id,
                {"created_at": iso_now(), "user_id": user_id},
            )
            if not won:
                return "duplicate"
            if not self._reserve_earnings_balance_tx(conn, user_id, amount):
                self._delete_entity_tx(conn, "stripe_event", event_id)
                return "insufficient"
            self._credit_workspace_balance_tx(conn, workspace_id, amount)
            recorded_at = dt.datetime.now(dt.UTC)
            self._insert_credit_trust_event_tx(
                conn,
                workspace_id=workspace_id,
                event_id=event_id,
                amount_microdollars=amount,
                provenance=CreditProvenance("grant", "system", None, recorded_at),
                recorded_at=recorded_at,
            )
            created_at = iso_now()
            self._insert_credit_movement_tx(
                conn,
                CreditMovement(
                    account_id=user_account_id,
                    movement_id=event_id,
                    kind="earnings_transfer_out",
                    amount_microdollars=-amount,
                    counterparty_account_id=workspace_id,
                    created_at=created_at,
                ),
            )
            self._insert_credit_movement_tx(
                conn,
                CreditMovement(
                    account_id=workspace_id,
                    movement_id=event_id,
                    kind="earnings_transfer_in",
                    amount_microdollars=amount,
                    counterparty_account_id=user_account_id,
                    created_at=created_at,
                ),
            )
            return "accepted"

        return self._run_transaction(transfer)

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

        def transfer(conn: Any) -> tuple[str, CreditMovement | None]:
            # Lock both workspaces in a stable order, also serializing pauses
            # and ownership changes with the money operation.
            workspaces = {
                wid: self._read_entity_tx(conn, "workspace", wid, Workspace, for_update=True)
                for wid in sorted((sender_workspace_id, recipient_workspace_id))
            }
            workspace = workspaces[sender_workspace_id]
            recipient_workspace = workspaces[recipient_workspace_id]
            if workspace is None:
                raise ValueError("sender_workspace_not_found")
            if recipient_workspace is None:
                raise ValueError("recipient_workspace_not_found")
            if workspace.billing_pause_causes or recipient_workspace.billing_pause_causes:
                return "paused", None
            # A shared owner row serializes sends from different workspaces,
            # including the first send of a day when the counter does not exist.
            owner = self._read_entity_tx(
                conn, "user", workspace.owner_user_id, User, for_update=True
            )
            if owner is None:
                raise ValueError("sender_owner_not_found")
            counter_id = f"{owner.id}:{day_start.date().isoformat()}"
            counter = self._read_entity_tx(conn, "user_transfer_daily", counter_id, dict)
            sent_today = int(counter["amount"]) if counter else 0
            outgoing = CreditMovement(
                account_id=sender_workspace_id,
                movement_id=transfer_id,
                kind="user_transfer_out",
                amount_microdollars=-amount,
                counterparty_account_id=recipient_workspace_id,
                created_at=_timestamp_string(occurred_at),
            )
            claim = conn.execute(
                "INSERT INTO tr_credit_movement "
                "(account_id, movement_id, kind, amount_microdollars, "
                "counterparty_account_id, custom_model_id, authorization_id, created_at) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s) "
                "ON CONFLICT (account_id, movement_id) DO NOTHING",
                (
                    outgoing.account_id,
                    outgoing.movement_id,
                    outgoing.kind,
                    _int8_param(outgoing.amount_microdollars),
                    outgoing.counterparty_account_id,
                    None,
                    None,
                    occurred_at,
                ),
                prepare=False,
            )
            if claim.rowcount == 0:
                row = conn.execute(
                "SELECT account_id, movement_id, kind, amount_microdollars, "
                "counterparty_account_id, custom_model_id, authorization_id, created_at "
                "FROM tr_credit_movement WHERE account_id = %s AND movement_id = %s",
                (sender_workspace_id, transfer_id),
                prepare=False,
                ).fetchone()
                if row is None:
                    raise RuntimeError("credit transfer claim disappeared")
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
                        created_at=_timestamp_string(row[7]),
                    ),
                )
            account = self._read_entity_tx(
                conn, "credit", sender_workspace_id, CreditAccount, for_update=True
            )
            if account is None:
                conn.execute(
                    "DELETE FROM tr_credit_movement WHERE account_id = %s AND movement_id = %s",
                    (sender_workspace_id, transfer_id),
                    prepare=False,
                )
                return "insufficient", None
            # Lock balance sets in a deterministic order for opposite-direction
            # transfers. The owner lock above serializes the daily cap across
            # all of that user's workspaces.
            balance_rows = conn.execute(
                "SELECT workspace_id, shard, total_credits, total_usage, reserved "
                "FROM tr_credit_balance WHERE workspace_id IN (%s, %s) "
                "ORDER BY workspace_id, shard FOR UPDATE",
                tuple(sorted((sender_workspace_id, recipient_workspace_id))),
                prepare=False,
            ).fetchall()
            sender_rows = [row for row in balance_rows if str(row[0]) == sender_workspace_id]
            if [int(row[1]) for row in sender_rows] != list(range(credit_shard_count(account))):
                raise ValueError("credit_balance_shard_missing")
            if sent_today + amount > cap:
                conn.execute(
                    "DELETE FROM tr_credit_movement WHERE account_id = %s AND movement_id = %s",
                    (sender_workspace_id, transfer_id),
                    prepare=False,
                )
                return "daily_limit", None
            available = sum(
                int(row[2]) - int(row[3]) - int(row[4]) for row in sender_rows
            )
            if available < amount:
                conn.execute(
                    "DELETE FROM tr_credit_movement WHERE account_id = %s AND movement_id = %s",
                    (sender_workspace_id, transfer_id),
                    prepare=False,
                )
                return "insufficient", None
            remaining = amount
            for _workspace_id, shard, credits, usage, reserved in sender_rows:
                take = min(remaining, max(0, int(credits) - int(usage) - int(reserved)))
                if take:
                    changed = conn.execute(
                        "UPDATE tr_credit_balance SET total_credits = total_credits - %s, "
                        "updated_at = CURRENT_TIMESTAMP WHERE workspace_id = %s AND shard = %s "
                        "AND total_credits - total_usage - reserved >= %s",
                        (_int8_param(take), sender_workspace_id, int(shard), _int8_param(take)),
                        prepare=False,
                    )
                    if changed.rowcount != 1:
                        raise RuntimeError("credit transfer debit guard lost")
                    remaining -= take
                if remaining == 0:
                    break
            if remaining:
                raise RuntimeError("credit transfer debit did not consume requested amount")
            self._credit_workspace_balance_tx(conn, recipient_workspace_id, amount)
            self._insert_credit_movement_tx(
                conn,
                CreditMovement(
                    account_id=recipient_workspace_id,
                    movement_id=transfer_id,
                    kind="user_transfer_in",
                    amount_microdollars=amount,
                    counterparty_account_id=sender_workspace_id,
                    created_at=outgoing.created_at,
                ),
            )
            self._write_entity_tx(
                conn, "user_transfer_daily", counter_id, {"amount": sent_today + amount}
            )
            return "accepted", outgoing

        return self._run_transaction(transfer)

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
        def upsert(conn: Any) -> RoutablePayoutProfile:
            company_link = self._read_entity_tx(
                conn,
                ROUTABLE_PAYOUT_PROFILE_COMPANY_KIND,
                profile.routable_company_id,
                dict,
                for_update=True,
            )
            if company_link is not None and company_link.get("user_id") != profile.user_id:
                raise StoreConflict("Routable company is already linked to another user")
            if company_link is None and not self._insert_entity_once_tx(
                conn,
                ROUTABLE_PAYOUT_PROFILE_COMPANY_KIND,
                profile.routable_company_id,
                {"user_id": profile.user_id},
            ):
                company_link = self._read_entity_tx(
                    conn,
                    ROUTABLE_PAYOUT_PROFILE_COMPANY_KIND,
                    profile.routable_company_id,
                    dict,
                    for_update=True,
                )
                if company_link is None or company_link.get("user_id") != profile.user_id:
                    raise StoreConflict("Routable company is already linked to another user")
            previous = self._read_entity_tx(
                conn,
                ROUTABLE_PAYOUT_PROFILE_KIND,
                profile.user_id,
                RoutablePayoutProfile,
                for_update=True,
            )
            if previous is not None and previous.routable_company_id != profile.routable_company_id:
                self._delete_entity_tx(
                    conn,
                    ROUTABLE_PAYOUT_PROFILE_COMPANY_KIND,
                    previous.routable_company_id,
                )
            self._write_entity_tx(
                conn,
                ROUTABLE_PAYOUT_PROFILE_KIND,
                profile.user_id,
                profile,
            )
            return profile

        return self._run_transaction(upsert)

    def reserve_earnings_cashout(
        self,
        cashout: EarningsCashout,
        *,
        idempotency_entity_id: str,
    ) -> tuple[str, EarningsCashout | None]:
        amount = self._positive_money_amount(cashout.amount_microdollars)
        entity_id = payout_entity_id(cashout.user_id, cashout.id)

        def reserve(conn: Any) -> tuple[str, EarningsCashout | None]:
            won = self._insert_entity_once_tx(
                conn,
                EARNINGS_CASHOUT_IDEMPOTENCY_KIND,
                idempotency_entity_id,
                {
                    "fingerprint": cashout.idempotency_fingerprint,
                    "payout_id": cashout.id,
                    "user_id": cashout.user_id,
                },
            )
            if not won:
                previous = self._read_entity_tx(
                    conn,
                    EARNINGS_CASHOUT_IDEMPOTENCY_KIND,
                    idempotency_entity_id,
                    dict,
                )
                if previous is None:
                    raise StoreConflict("cash-out idempotency insert lost its row")
                if previous.get("fingerprint") != cashout.idempotency_fingerprint:
                    return "conflict", None
                existing = self._read_entity_tx(
                    conn,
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
            if not self._insert_entity_once_tx(
                conn,
                EARNINGS_CASHOUT_KIND,
                entity_id,
                cashout,
            ):
                self._delete_entity_tx(
                    conn,
                    EARNINGS_CASHOUT_IDEMPOTENCY_KIND,
                    idempotency_entity_id,
                )
                return "conflict", None
            if not self._insert_entity_once_tx(
                conn,
                EARNINGS_CASHOUT_EXTERNAL_KIND,
                cashout.external_id,
                {"user_id": cashout.user_id, "payout_id": cashout.id},
            ):
                self._delete_entity_tx(conn, EARNINGS_CASHOUT_KIND, entity_id)
                self._delete_entity_tx(
                    conn,
                    EARNINGS_CASHOUT_IDEMPOTENCY_KIND,
                    idempotency_entity_id,
                )
                return "conflict", None
            if not self._reserve_earnings_balance_tx(conn, cashout.user_id, amount):
                self._delete_entity_tx(conn, EARNINGS_CASHOUT_KIND, entity_id)
                self._delete_entity_tx(
                    conn,
                    EARNINGS_CASHOUT_EXTERNAL_KIND,
                    cashout.external_id,
                )
                self._delete_entity_tx(
                    conn,
                    EARNINGS_CASHOUT_IDEMPOTENCY_KIND,
                    idempotency_entity_id,
                )
                return "insufficient", None
            self._insert_credit_movement_tx(
                conn,
                CreditMovement(
                    account_id=f"user:{cashout.user_id}",
                    movement_id=f"earnings_cashout:{cashout.id}",
                    kind="earnings_cashout_reserved",
                    amount_microdollars=-amount,
                    counterparty_account_id="routable",
                    created_at=cashout.created_at,
                ),
            )
            return "accepted", cashout

        return self._run_transaction(reserve)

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
        bounded = max(0, min(int(limit), 100))

        def list_records(conn: Any) -> list[EarningsCashout]:
            rows = conn.execute(
                "SELECT body FROM tr_entities WHERE kind = %s "
                "AND id LIKE %s ESCAPE '\\\\' ORDER BY id LIMIT %s",
                (
                    EARNINGS_CASHOUT_KIND,
                    self._like_prefix(f"{user_id}#"),
                    bounded,
                ),
            ).fetchall()
            return [
                EarningsCashout(**(json.loads(row[0]) if isinstance(row[0], str) else row[0]))
                for row in rows
            ]

        return self._run_transaction(list_records)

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

        def mark(conn: Any) -> EarningsCashout | None:
            existing = self._read_entity_tx(
                conn,
                EARNINGS_CASHOUT_KIND,
                entity_id,
                EarningsCashout,
                for_update=True,
            )
            if existing is None:
                return None
            if increment_attempts and not existing.can_submit_payable():
                return existing
            payable_id = routable_payable_id or existing.routable_payable_id
            link: dict[str, Any] | None = None
            if payable_id:
                link = self._read_entity_tx(
                    conn,
                    EARNINGS_CASHOUT_PAYABLE_KIND,
                    payable_id,
                    dict,
                    for_update=True,
                )
                if link is not None and (
                    link.get("user_id") != user_id or link.get("payout_id") != payout_id
                ):
                    raise StoreConflict("Routable payable is already linked")
                if link is None and not self._insert_entity_once_tx(
                    conn,
                    EARNINGS_CASHOUT_PAYABLE_KIND,
                    payable_id,
                    {"user_id": user_id, "payout_id": payout_id},
                ):
                    link = self._read_entity_tx(
                        conn,
                        EARNINGS_CASHOUT_PAYABLE_KIND,
                        payable_id,
                        dict,
                        for_update=True,
                    )
                    if link is None or (
                        link.get("user_id") != user_id or link.get("payout_id") != payout_id
                    ):
                        raise StoreConflict("Routable payable is already linked")
            balance_status = (
                "paid" if routable_status in ROUTABLE_PAID_STATUSES else existing.balance_status
            )
            balance_revision = existing.balance_revision
            if (
                existing.balance_status == "released"
                and routable_status in ROUTABLE_PENDING_STATUSES | ROUTABLE_PAID_STATUSES
            ):
                cursor = conn.execute(
                    "UPDATE tr_earnings_balance "
                    "SET total_transferred = total_transferred + %s, "
                    "updated_at = CURRENT_TIMESTAMP "
                    "WHERE user_id = %s AND shard = 0",
                    (_int8_param(existing.amount_microdollars), user_id),
                    prepare=False,
                )
                if cursor.rowcount != 1:
                    raise StoreConflict("cash-out earnings account is missing")
                balance_revision += 1
                balance_status = "paid" if routable_status in ROUTABLE_PAID_STATUSES else "reserved"
                self._insert_credit_movement_tx(
                    conn,
                    CreditMovement(
                        account_id=f"user:{user_id}",
                        movement_id=(f"earnings_cashout_reinstated:{payout_id}:{balance_revision}"),
                        kind="earnings_cashout_reinstated",
                        amount_microdollars=-existing.amount_microdollars,
                        counterparty_account_id="routable",
                    ),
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
            self._write_entity_tx(conn, EARNINGS_CASHOUT_KIND, entity_id, updated)
            return updated

        return self._run_transaction(mark)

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

        def release(conn: Any) -> tuple[str, EarningsCashout | None]:
            existing = self._read_entity_tx(
                conn,
                EARNINGS_CASHOUT_KIND,
                entity_id,
                EarningsCashout,
                for_update=True,
            )
            if existing is None:
                return "not_found", None
            if existing.balance_status == "released":
                return "duplicate", existing
            if state == "rejected" and routable_status is None and not existing.can_release_rejected_create():
                return "unconfirmed", existing
            if not self._release_earnings_balance_tx(
                conn,
                user_id,
                existing.amount_microdollars,
            ):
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
                conn,
                CreditMovement(
                    account_id=f"user:{user_id}",
                    movement_id=(f"earnings_cashout_reversal:{payout_id}:{balance_revision}"),
                    kind="earnings_cashout_reversed",
                    amount_microdollars=existing.amount_microdollars,
                    counterparty_account_id="routable",
                ),
            )
            self._write_entity_tx(conn, EARNINGS_CASHOUT_KIND, entity_id, updated)
            return "released", updated

        return self._run_transaction(release)

    def ensure_earnings_account(self, user_id: str) -> None:
        def ensure(conn: Any) -> None:
            self._ensure_earnings_account_tx(conn, user_id)

        self._run_transaction(ensure)

    def earnings_summary(
        self,
        user_id: str,
        *,
        allow_stale: bool = False,
    ) -> dict[str, int]:
        def read(conn: Any) -> dict[str, int]:
            row = conn.execute(
                "SELECT total_earned, total_transferred "
                "FROM tr_earnings_balance WHERE user_id = %s AND shard = 0",
                (user_id,),
            ).fetchone()
            earned, transferred = (0, 0) if row is None else (int(row[0]), int(row[1]))
            return {
                "total_earned": earned,
                "total_transferred": transferred,
                "available": earned - transferred,
            }

        return self._run_transaction(read)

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
        query = (
            "SELECT account_id, movement_id, kind, amount_microdollars, "
            "counterparty_account_id, custom_model_id, authorization_id, created_at "
            "FROM tr_credit_movement WHERE account_id = %s"
        )
        params: list[Any] = [account_id]
        if kinds is not None:
            query += " AND kind IN (" + ", ".join(["%s"] * len(kinds)) + ")"
            params.extend(kinds)
        if before is not None:
            query += " AND created_at < %s"
            params.append(_parse_timestamp(before))
        query += " ORDER BY created_at DESC, movement_id DESC LIMIT %s"
        params.append(max(0, int(limit)))

        def read(conn: Any) -> list[CreditMovement]:
            rows = conn.execute(query, tuple(params)).fetchall()
            return [
                CreditMovement(
                    account_id=str(row[0]),
                    movement_id=str(row[1]),
                    kind=str(row[2]),
                    amount_microdollars=int(row[3]),
                    counterparty_account_id=(None if row[4] is None else str(row[4])),
                    custom_model_id=None if row[5] is None else str(row[5]),
                    authorization_id=None if row[6] is None else str(row[6]),
                    created_at=_timestamp_string(row[7]),
                )
                for row in rows
            ]

        return self._run_transaction(read)

    def custom_model_earnings_by_model(
        self,
        user_id: str,
        *,
        since: str,
    ) -> dict[str, int]:
        def read(conn: Any) -> dict[str, int]:
            rows = conn.execute(
                "SELECT custom_model_id, SUM(amount_microdollars) "
                "FROM tr_credit_movement "
                "WHERE account_id = %s AND kind = 'custom_model_payout' "
                "AND custom_model_id IS NOT NULL AND created_at >= %s "
                "GROUP BY custom_model_id",
                (f"user:{user_id}", _parse_timestamp(since)),
            ).fetchall()
            return {str(row[0]): int(row[1]) for row in rows}

        return self._run_transaction(read)

    def get_lifetime_topup_microdollars(
        self,
        user_id: str,
        *,
        allow_stale: bool = False,
    ) -> int:
        def read(conn: Any) -> int:
            row = conn.execute(
                "SELECT total_microdollars FROM tr_user_lifetime_topup WHERE user_id = %s",
                (user_id,),
            ).fetchone()
            return 0 if row is None else int(row[0])

        return self._run_transaction(read)

    def add_lifetime_topup(
        self,
        user_id: str,
        amount_microdollars: int,
        event_id: str,
    ) -> bool:
        amount = self._positive_money_amount(amount_microdollars)

        def add(conn: Any) -> bool:
            won = self._insert_entity_once_tx(
                conn,
                "stripe_event",
                event_id,
                {"created_at": iso_now(), "lifetime_topup_user_id": user_id},
            )
            if not won:
                return False
            conn.execute(
                "INSERT INTO tr_user_lifetime_topup "
                "(user_id, total_microdollars, updated_at) "
                "VALUES (%s, %s, CURRENT_TIMESTAMP) "
                "ON CONFLICT (user_id) DO UPDATE SET "
                "total_microdollars = "
                "tr_user_lifetime_topup.total_microdollars + EXCLUDED.total_microdollars, "
                "updated_at = CURRENT_TIMESTAMP",
                (user_id, amount),
            )
            return True

        return self._run_transaction(add)

    def _typed_credit_snapshot_tx(
        self, conn: Any, workspace_id: str
    ) -> tuple[int, int, int] | None:
        account = self._read_entity_tx(conn, "credit", workspace_id, CreditAccount)
        if account is None:
            return None
        shard_count = credit_shard_count(account)
        rows = conn.execute(
            "SELECT shard, total_credits, total_usage, reserved "
            "FROM tr_credit_balance WHERE workspace_id = %s "
            "AND shard >= 0 AND shard < %s ORDER BY shard",
            (workspace_id, shard_count),
        ).fetchall()
        if [int(row[0]) for row in rows] != list(range(shard_count)):
            raise ValueError("credit_balance_shard_missing")
        return (
            sum(int(row[1]) for row in rows),
            sum(int(row[2]) for row in rows),
            sum(int(row[3]) for row in rows),
        )

    def typed_credit_snapshot(self, workspace_id: str) -> tuple[int, int, int] | None:
        return self._run_transaction(
            lambda conn: self._typed_credit_snapshot_tx(conn, workspace_id)
        )

    def _read_reservation_idempotency_tx(
        self, conn: Any, workspace_id: str, key_hash: str, idempotency_key: str,
    ) -> tuple[Reservation | None, bool]:
        """Return an owned reservation and whether its index is terminal."""
        index_id = _reservation_idempotency_id(workspace_id, key_hash, idempotency_key)
        pointer = self._read_entity_tx(
            conn, _RESERVATION_IDEMPOTENCY_SCOPED_KIND, index_id, dict, for_update=True,
        )
        if pointer is None:
            # 2026-09-20: stop writing the legacy pointer once every Postgres plane runs
            # this version; then remove the read fallback after the legacy index drains.
            legacy = self._read_entity_tx(
                conn, _RESERVATION_IDEMPOTENCY_KIND, idempotency_key, dict,
            )
            legacy_id = (legacy or {}).get("id") or (legacy or {}).get("reservation_id")
            existing = (
                self._read_entity_tx(conn, _RESERVATION_KIND, str(legacy_id), Reservation)
                if legacy_id else None
            )
            if (
                existing is None
                or existing.workspace_id != workspace_id
                or existing.key_hash != key_hash
            ):
                return None, False
            if self._insert_entity_once_tx(conn, _RESERVATION_IDEMPOTENCY_SCOPED_KIND, index_id, legacy):
                return existing, (legacy or {}).get("reason") == "billing_paused"
            pointer = self._read_entity_tx(
                conn, _RESERVATION_IDEMPOTENCY_SCOPED_KIND, index_id, dict, for_update=True,
            )
        reservation_id = (pointer or {}).get("id") or (pointer or {}).get("reservation_id")
        terminal = (pointer or {}).get("reason") == "billing_paused"
        if not reservation_id:
            return None, terminal
        existing = self._read_entity_tx(conn, _RESERVATION_KIND, str(reservation_id), Reservation)
        if (
            existing is None
            or existing.workspace_id != workspace_id
            or existing.key_hash != key_hash
        ):
            return None, False
        return existing, terminal

    def reserve(
        self,
        workspace_id: str,
        key_hash: str,
        amount_microdollars: int,
        *,
        idempotency_key: str | None = None,
        key_reserved_microdollars: int | None = None,
    ) -> Reservation:
        attempt_key_hold = (
            max(0, int(key_reserved_microdollars))
            if key_reserved_microdollars is not None else amount_microdollars
        )
        reservation = Reservation(
            id=str(uuid.uuid4()),
            workspace_id=workspace_id,
            key_hash=key_hash,
            amount_microdollars=int(amount_microdollars),
            idempotency_key=idempotency_key,
        )

        from trusted_router.storage_legacy_trust import BillingPausedError, postgres_pause

        def reserve_credit(conn: Any) -> Reservation | None:
            index_id = (
                _reservation_idempotency_id(workspace_id, key_hash, idempotency_key)
                if idempotency_key is not None else None
            )
            armed = trust_program_armed(self)
            paused, epoch = postgres_pause(conn, workspace_id) if armed else (False, None)
            existing, terminal = None, False

            def reject() -> None:
                from trusted_router.storage_legacy_trust import reject_postgres_reservation

                if existing is not None:
                    reject_postgres_reservation(conn, self, existing.id)
                if index_id is not None:
                    self._write_entity_tx(conn, _RESERVATION_IDEMPOTENCY_SCOPED_KIND, index_id,
                                          {"reason": "billing_paused"})
                    self._write_entity_tx(conn, _GATEWAY_IDEMPOTENCY_KIND,
                        _gateway_idempotency_id(workspace_id, key_hash, idempotency_key or ""),
                        {"reason": "billing_paused"})
                self._release_key_hold_tx(conn, key_hash, attempt_key_hold,
                                          usage_type=UsageType.CREDITS, window_amount=0)

            if idempotency_key is not None:
                existing, terminal = self._read_reservation_idempotency_tx(
                    conn, workspace_id, key_hash, idempotency_key,
                )
            if paused or terminal:
                reject()
                return None
            if existing is not None:
                return existing
            if index_id is not None and idempotency_key is not None:
                if not self._insert_entity_once_tx(conn, _RESERVATION_IDEMPOTENCY_SCOPED_KIND, index_id, reservation):
                    existing, terminal = self._read_reservation_idempotency_tx(
                        conn, workspace_id, key_hash, idempotency_key,
                    )
                    if terminal:
                        reject()
                        return None
                    if existing is not None:
                        return existing
                    raise RuntimeError("reservation idempotency pointer does not resolve to a reservation")
                # 2026-09-20: stop writing the legacy pointer once every Postgres plane runs
                # this version; then remove the read fallback after the legacy index drains.
                # On optimistic DSQL-style backends, a conflict retries into the normal fallback.
                if not self._insert_entity_once_tx(conn, _RESERVATION_IDEMPOTENCY_KIND, idempotency_key, reservation):
                    legacy = self._read_entity_tx(conn, _RESERVATION_IDEMPOTENCY_KIND, idempotency_key, dict)
                    rid = (legacy or {}).get("id") or (legacy or {}).get("reservation_id")
                    other = self._read_entity_tx(conn, _RESERVATION_KIND, str(rid), Reservation) if rid else None
                    if other is not None and other.workspace_id == workspace_id and other.key_hash == key_hash:
                        self._write_entity_tx(conn, _RESERVATION_IDEMPOTENCY_SCOPED_KIND, index_id, legacy)
                        return other

            inserted = self._insert_entity_once_tx(
                conn,
                _RESERVATION_KIND,
                reservation.id,
                reservation,
            )
            if not inserted:
                raise RuntimeError("reservation id collision")

            cursor = conn.execute(
                "UPDATE tr_credit_balance "
                "SET reserved = reserved + %s, updated_at = CURRENT_TIMESTAMP "
                "WHERE workspace_id = %s AND shard = 0 "
                "AND total_credits - total_usage - reserved >= %s",
                (
                    reservation.amount_microdollars,
                    workspace_id,
                    reservation.amount_microdollars,
                ),
            )
            if cursor.rowcount != 1:
                raise ValueError("insufficient credits")
            if trust_program_armed(self):
                self._write_entity_tx(conn, "reservation_pause_epoch", reservation.id, {"pause_epoch": epoch})
            return reservation

        result = self._run_transaction(reserve_credit)
        if result is None:
            raise BillingPausedError()
        return result

    def settle(
        self,
        reservation_id: str,
        actual_microdollars: int,
    ) -> None:
        self._finalize_reservation(
            reservation_id,
            actual_microdollars=int(actual_microdollars),
            operation="settle",
        )

    def refund(self, reservation_id: str) -> None:
        self._finalize_reservation(
            reservation_id,
            actual_microdollars=0,
            operation="refund",
        )

    def _finalize_reservation(
        self,
        reservation_id: str,
        *,
        actual_microdollars: int,
        operation: str,
    ) -> None:
        def finalize(conn: Any) -> None:
            reservation = self._read_entity_tx(
                conn,
                _RESERVATION_KIND,
                reservation_id,
                Reservation,
            )
            if reservation is None:
                raise KeyError(reservation_id)

            won = self._insert_entity_once_tx(
                conn,
                _RESERVATION_FINALIZATION_KIND,
                reservation_id,
                {
                    "actual_microdollars": actual_microdollars,
                    "operation": operation,
                },
            )
            if not won:
                return

            cursor = conn.execute(
                "UPDATE tr_credit_balance "
                "SET reserved = reserved - %s, "
                "total_usage = total_usage + %s, "
                "updated_at = CURRENT_TIMESTAMP "
                "WHERE workspace_id = %s AND shard = 0 AND reserved >= %s",
                (
                    reservation.amount_microdollars,
                    actual_microdollars,
                    reservation.workspace_id,
                    reservation.amount_microdollars,
                ),
            )
            if cursor.rowcount != 1:
                raise RuntimeError("reservation release row-count != 1")

        self._run_transaction(finalize)

    # --- Cross-plane credit transfer ---------------------------------------
    #
    # See trusted_router.credit_transfer for the state machine, which plane
    # holds the value in each state, and the conservation invariant. Every
    # transition below pairs an INSERT-ONCE row with the balance change it
    # authorizes, in ONE transaction, so a retry re-runs an insert that loses
    # and therefore moves nothing.

    def open_credit_transfer(
        self,
        *,
        transfer_id: str,
        workspace_id: str,
        amount_microdollars: int,
        destination: str,
    ) -> CreditTransfer:
        """SOURCE side: debit into escrow. Value becomes held by THIS plane.

        Idempotent on `transfer_id`: a redelivered open returns the existing
        record and debits nothing. Raises ValueError("insufficient credits")
        when the workspace cannot cover the amount — a CONDITIONAL debit, never
        a blind decrement, so two concurrent transfers cannot overdraw between
        a read and a write.
        """
        transfer_id = validate_transfer_id(transfer_id)
        amount = validate_amount(amount_microdollars)
        transfer = CreditTransfer(
            id=transfer_id,
            workspace_id=workspace_id,
            amount_microdollars=amount,
            destination=str(destination or ""),
            state=credit_transfer.ESCROWED,
        )

        def open_transfer(conn: Any) -> CreditTransfer:
            # Insert-once FIRST: if this loses, the debit below must not run.
            won = self._insert_entity_once_tx(conn, _CREDIT_TRANSFER_KIND, transfer_id, transfer)
            if not won:
                existing = self._read_entity_tx(
                    conn, _CREDIT_TRANSFER_KIND, transfer_id, CreditTransfer
                )
                if existing is None:
                    raise RuntimeError("credit transfer row disappeared after conflict")
                # Idempotency is keyed on the id, but the id alone does not
                # identify the AGREEMENT. Returning a transfer escrowed for
                # destination A to a caller holding a client for destination B
                # lets push/cancel ask the WRONG plane for a verdict on value
                # this plane is holding for someone else — and a REJECTED
                # tombstone written by B releases the escrow while A may have
                # already accepted. That is a double-spend, not a retry.
                #
                # recover_credit_transfers already skips on this exact
                # mismatch; the check belongs here too, where every caller
                # passes through.
                #
                # The workspace and amount are checked for the same reason. An
                # operator funding workspace B with an id already spent on
                # workspace A would otherwise be handed A's record and told
                # "delivered" — a 200 for a transfer that moved nothing for B,
                # and no field in the reply to notice it by.
                credit_transfer.require_matching_transfer(
                    transfer_id,
                    existing,
                    workspace_id=workspace_id,
                    amount_microdollars=amount,
                    destination=destination,
                )
                return existing
            self._write_entity_tx(
                conn,
                _CREDIT_TRANSFER_OPEN_KIND,
                transfer_id,
                {"transfer_id": transfer_id},
            )
            cursor = conn.execute(
                "UPDATE tr_credit_balance "
                "SET total_credits = total_credits - %s, updated_at = CURRENT_TIMESTAMP "
                "WHERE workspace_id = %s AND shard = 0 "
                "AND total_credits - total_usage - reserved >= %s",
                (amount, workspace_id, amount),
            )
            if cursor.rowcount != 1:
                # Rolls the whole transaction back, including the insert-once
                # row, so the same transfer id stays usable after the customer
                # tops up. A refused transfer must leave no trace.
                raise ValueError("insufficient credits")
            return transfer

        return self._run_transaction(open_transfer)

    def get_credit_transfer(self, transfer_id: str) -> CreditTransfer | None:
        return self._read_entity(_CREDIT_TRANSFER_KIND, transfer_id, CreditTransfer)

    def list_open_credit_transfers(
        self, limit: int = 100, *, after_id: str = ""
    ) -> list[CreditTransfer]:
        """Transfers still in ESCROWED — the recovery queue.

        Bounded PK-prefix scan of the open index, which the resolve path
        deletes from. A transfer appears here exactly while its fate is
        unknown, which is precisely what a recovery pass must ask the
        destination about.

        PAGED, because not every row leaves the queue by being resolved. A
        transfer escrowed for a DIFFERENT destination is skipped on every pass
        and stays in the index; once `limit` of those sort ahead of the live
        escrows, an unpaged "first N" would return nothing but skips forever
        and silently stop recovering anything else. `after_id` lets the driver
        walk past them.
        """
        bounded = max(1, min(int(limit), 500))
        cursor_id = str(after_id or "")

        def read(conn: Any) -> list[CreditTransfer]:
            rows = conn.execute(
                "SELECT id FROM tr_entities WHERE kind = %s AND id > %s ORDER BY id LIMIT %s",
                (_CREDIT_TRANSFER_OPEN_KIND, cursor_id, bounded),
            ).fetchall()
            transfers = []
            for row in rows:
                entity_id = str(row[0])
                transfer = self._read_entity_tx(
                    conn, _CREDIT_TRANSFER_KIND, entity_id, CreditTransfer
                )
                if transfer is not None and transfer.state == credit_transfer.ESCROWED:
                    transfers.append(transfer)
                    continue
                # An index row whose transfer is resolved (or absent) is
                # garbage: resolve deletes both in one transaction, so this
                # only exists after a partial repair. Dropping it here keeps
                # "a row in the index means an escrowed transfer is returned"
                # true, which is what lets the driver page on the last
                # RETURNED id without a filtered-out row stalling the walk.
                self._delete_entity_tx(conn, _CREDIT_TRANSFER_OPEN_KIND, entity_id)
            return transfers

        return self._run_transaction(read)

    def resolve_credit_transfer(self, *, transfer_id: str, outcome: str) -> CreditTransfer:
        """SOURCE side: record the DESTINATION's verdict, and only that.

        ACCEPTED -> DELIVERED: value is now held by the destination; the source
        balance is untouched (it was debited at escrow).
        REJECTED -> RETURNED: the escrowed amount is credited back here, in the
        same transaction that records the state, so it cannot be returned
        twice.

        This plane never invents a verdict. A repeat of the SAME verdict is a
        no-op; a DISAGREEING one raises CreditTransferConflict rather than
        applying a second balance change.

        THE GUARD IS THE INSERT-ONCE ROW, not the state read. Reading the
        transfer and branching on `state` in Python decides on a snapshot: two
        transactions that both read ESCROWED — an operator cancel racing the
        recovery pass, which the recovery docstring explicitly says is safe —
        would both fall through and both run the refund. The read is still
        taken FOR UPDATE so the ordinary case serializes on the row, but
        correctness rests on the insert, which is the same mechanism
        `open_credit_transfer` and `claim_credit_transfer` already use and the
        one this transition was missing.
        """
        transfer_id = validate_transfer_id(transfer_id)
        outcome = validate_outcome(outcome)
        target_state = credit_transfer.STATE_FOR_OUTCOME[outcome]

        def resolve(conn: Any) -> CreditTransfer:
            existing = self._read_entity_tx(
                conn, _CREDIT_TRANSFER_KIND, transfer_id, CreditTransfer, for_update=True
            )
            if existing is None:
                raise KeyError(transfer_id)
            if existing.state != credit_transfer.ESCROWED:
                if existing.state != target_state:
                    raise CreditTransferConflict(
                        f"transfer {transfer_id} is {existing.state}; "
                        f"cannot re-resolve it as {target_state}"
                    )
                return existing
            resolved = dataclasses.replace(existing, state=target_state, resolved_at=iso_now())
            # Insert-once FIRST, exactly as at escrow: if this loses, the
            # balance change below must not run. The loser learns the winner's
            # verdict instead of applying a second one.
            won = self._insert_entity_once_tx(
                conn,
                _CREDIT_TRANSFER_RESOLUTION_KIND,
                transfer_id,
                {
                    "outcome": outcome,
                    "workspace_id": existing.workspace_id,
                    "amount_microdollars": existing.amount_microdollars,
                    "resolved_at": resolved.resolved_at,
                },
            )
            if not won:
                recorded = self._read_entity_tx(
                    conn, _CREDIT_TRANSFER_RESOLUTION_KIND, transfer_id, dict
                )
                if recorded is None:
                    raise RuntimeError("credit transfer resolution disappeared")
                decided = str(recorded["outcome"])
                if decided != outcome:
                    raise CreditTransferConflict(
                        f"transfer {transfer_id} was already resolved as "
                        f"{decided}; cannot re-resolve it as {outcome}"
                    )
                # Same verdict, already applied by the winner. The transfer row
                # this transaction read was stale; report the settled shape
                # without touching a balance.
                return dataclasses.replace(
                    existing,
                    state=credit_transfer.STATE_FOR_OUTCOME[decided],
                    resolved_at=str(recorded.get("resolved_at") or "") or None,
                )
            self._write_entity_tx(conn, _CREDIT_TRANSFER_KIND, transfer_id, resolved)
            # Leaves the recovery queue only now: while this row exists the
            # fate is unknown and a recovery pass must keep asking.
            self._delete_entity_tx(conn, _CREDIT_TRANSFER_OPEN_KIND, transfer_id)
            if outcome == credit_transfer.REJECTED:
                cursor = conn.execute(
                    "UPDATE tr_credit_balance "
                    "SET total_credits = total_credits + %s, "
                    "updated_at = CURRENT_TIMESTAMP "
                    "WHERE workspace_id = %s AND shard = 0",
                    (existing.amount_microdollars, existing.workspace_id),
                )
                if cursor.rowcount != 1:
                    raise RuntimeError(
                        "missing authoritative tr_credit_balance for "
                        f"workspace {existing.workspace_id}"
                    )
            return resolved

        return self._run_transaction(resolve)

    def claim_credit_transfer(
        self,
        *,
        transfer_id: str,
        workspace_id: str,
        amount_microdollars: int,
        source: str,
        accept: bool,
    ) -> str:
        """DESTINATION side: decide a transfer's fate, exactly once.

        Returns the DECIDED outcome, which may differ from `accept` — the
        first writer wins and every later caller learns that verdict instead
        of overriding it. That single insert-once row is what makes a
        duplicate delivery credit once, and what makes an accept that races a
        cancel resolve one way for both planes.

        On ACCEPTED the local balance is credited in the same transaction as
        the row, so the row existing and the money existing are the same fact.
        """
        transfer_id = validate_transfer_id(transfer_id)
        amount = validate_amount(amount_microdollars)
        requested = credit_transfer.ACCEPTED if accept else credit_transfer.REJECTED

        def claim(conn: Any) -> str:
            won = self._insert_entity_once_tx(
                conn,
                _CREDIT_TRANSFER_CLAIM_KIND,
                transfer_id,
                {
                    "outcome": requested,
                    "workspace_id": workspace_id,
                    "amount_microdollars": amount,
                    "source": str(source or ""),
                    "created_at": iso_now(),
                },
            )
            if not won:
                recorded = self._read_entity_tx(
                    conn, _CREDIT_TRANSFER_CLAIM_KIND, transfer_id, dict
                )
                if recorded is None:
                    raise RuntimeError("credit transfer claim disappeared after conflict")
                # The recorded verdict answers for the (workspace, amount) it
                # was written with, and for NO other. Replaying it blindly is
                # how a second source plane gets "accepted" for free: it
                # debited, nothing here was credited, and both planes report
                # success. Two AWS regions pushing an operator-chosen id like
                # "topup-2026-08" is enough to reach it. Refuse instead — the
                # source treats a non-200 as unknown and keeps the value
                # escrowed, which is recoverable; a false "accepted" is not.
                credit_transfer.require_matching_transfer(
                    transfer_id,
                    recorded,
                    workspace_id=workspace_id,
                    amount_microdollars=amount,
                    source=str(source or ""),
                )
                return str(recorded["outcome"])
            if requested == credit_transfer.REJECTED:
                return credit_transfer.REJECTED
            cursor = conn.execute(
                "UPDATE tr_credit_balance "
                "SET total_credits = total_credits + %s, "
                "source_updated_at = CURRENT_TIMESTAMP, "
                "updated_at = CURRENT_TIMESTAMP "
                "WHERE workspace_id = %s AND shard = 0",
                (amount, workspace_id),
            )
            if cursor.rowcount != 1:
                # No balance row means no such workspace here. Rolling back
                # discards the claim row too, so the source can retry once the
                # workspace has been federated rather than being told the
                # transfer was accepted by a plane that never credited it.
                raise ValueError(f"no credit balance for workspace {workspace_id} on this plane")
            recorded_at = dt.datetime.now(dt.UTC)
            self._insert_credit_trust_event_tx(
                conn,
                workspace_id=workspace_id,
                event_id=transfer_id,
                amount_microdollars=amount,
                provenance=CreditProvenance("grant", "system", None, recorded_at),
                recorded_at=recorded_at,
            )
            return credit_transfer.ACCEPTED

        return self._run_transaction(claim)

    def update_auto_refill_settings(
        self,
        workspace_id: str,
        *,
        enabled: bool,
        threshold_microdollars: int,
        amount_microdollars: int,
    ) -> CreditAccount | None:
        self._not_implemented("update_auto_refill_settings")

    def set_stripe_customer(
        self,
        workspace_id: str,
        *,
        customer_id: str,
        payment_method_id: str | None = None,
        reset_declines: Literal["", "keep_wait", "now"] = "",
    ) -> CreditAccount | None:
        self._not_implemented("set_stripe_customer")

    def clear_stripe_payment_method(self, workspace_id: str) -> CreditAccount | None:
        self._not_implemented("clear_stripe_payment_method")

    def claim_auto_refill(
        self, expected: CreditAccount, *, candidate: str, payload_hash: str,
    ) -> tuple[str, str | None]:
        self._not_implemented("claim_auto_refill")

    def record_auto_refill_outcome(
        self,
        workspace_id: str,
        *,
        status: str,
        attempt_key: str | None = None,
    ) -> CreditAccount | None:
        self._not_implemented("record_auto_refill_outcome")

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

        def txn(conn: Any) -> TopupFailureNotice | None:
            for _attempt in range(_MEMBER_INSERT_ATTEMPTS):
                existing = self._read_entity_tx(
                    conn,
                    TOPUP_FAILURE_NOTICE_KIND,
                    workspace_id,
                    TopupFailureNotice,
                    for_update=True,
                )
                if existing is not None:
                    break
                created = apply_topup_failure_notice(
                    None,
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
                if created is None:
                    return None
                if self._insert_entity_once_tx(
                    conn, TOPUP_FAILURE_NOTICE_KIND, workspace_id, created
                ):
                    return created
            else:
                raise StoreConflict("topup failure notice row kept vanishing between insert and read")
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
            self._write_entity_tx(conn, TOPUP_FAILURE_NOTICE_KIND, workspace_id, updated)
            return updated

        return self._run_transaction(txn)

    def record_topup_session_expired(
        self,
        workspace_id: str,
        *,
        payment_intent_id: str,
        now: dt.datetime,
        current_credits_microdollars: int,
    ) -> bool:
        def txn(conn: Any) -> bool:
            for _attempt in range(_MEMBER_INSERT_ATTEMPTS):
                existing = self._read_entity_tx(
                    conn,
                    TOPUP_FAILURE_NOTICE_KIND,
                    workspace_id,
                    TopupFailureNotice,
                    for_update=True,
                )
                if existing is not None:
                    break
                created, changed, should_enqueue = apply_topup_session_expired(
                    None,
                    workspace_id,
                    payment_intent_id=payment_intent_id,
                    now=now,
                    current_credits_microdollars=current_credits_microdollars,
                )
                if not changed:
                    return should_enqueue
                if self._insert_entity_once_tx(
                    conn, TOPUP_FAILURE_NOTICE_KIND, workspace_id, created
                ):
                    return should_enqueue
            else:
                raise StoreConflict("topup failure notice row kept vanishing between insert and read")
            notice, changed, should_enqueue = apply_topup_session_expired(
                existing,
                workspace_id,
                payment_intent_id=payment_intent_id,
                now=now,
                current_credits_microdollars=current_credits_microdollars,
            )
            if changed:
                self._write_entity_tx(conn, TOPUP_FAILURE_NOTICE_KIND, workspace_id, notice)
            return should_enqueue

        return self._run_transaction(txn)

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
        def txn(conn: Any) -> TopupFailureEmailClaim | None:
            notice = self._read_entity_tx(
                conn,
                TOPUP_FAILURE_NOTICE_KIND,
                workspace_id,
                TopupFailureNotice,
                for_update=True,
            )
            if not can_claim_topup_failure_notice(
                notice,
                payment_intent_id=payment_intent_id,
                expected_failure_event_id=expected_failure_event_id,
                user_id=user_id,
                now=now,
            ):
                return None
            # Only this feature's own notice and cooldown rows are locked. The
            # workspace, user, membership and balance reads are deliberately
            # unlocked: a courtesy email must never block or deadlock account
            # closure, a payment or a refund. A change committing between these
            # reads and the claim's commit is an accepted race.
            workspace = self._read_entity_tx(conn, "workspace", workspace_id, Workspace)
            if workspace is None or workspace.deleted:
                return None
            user = self._read_entity_tx(conn, "user", user_id, User)
            if not topup_failure_recipient_eligible(user, expected_recipient_email):
                return None
            if not self._user_can_manage_tx(conn, user_id, workspace_id):
                return None
            snapshot = self._typed_credit_snapshot_tx(conn, workspace_id)
            if snapshot is None:
                return None
            current_credits = snapshot[0]
            if not can_claim_topup_failure_notice(
                notice,
                payment_intent_id=payment_intent_id,
                expected_failure_event_id=expected_failure_event_id,
                user_id=user_id,
                now=now,
                current_credits_microdollars=current_credits,
            ):
                return None
            for _attempt in range(_MEMBER_INSERT_ATTEMPTS):
                existing_user = self._read_entity_tx(
                    conn,
                    TOPUP_FAILURE_EMAIL_USER_KIND,
                    user_id,
                    TopupFailureEmailUser,
                    for_update=True,
                )
                if existing_user is not None:
                    break
                claimed = apply_topup_failure_email_claim(
                    notice,
                    None,
                    user_id,
                    payment_intent_id,
                    now,
                    current_credits,
                    expected_failure_event_id=expected_failure_event_id,
                )
                if claimed is None:
                    return None
                updated_notice, created_user, claim = claimed
                # Insert the per-user row first so losing an absent-row race
                # never mutates the notice row before the cooldown re-check.
                if self._insert_entity_once_tx(
                    conn, TOPUP_FAILURE_EMAIL_USER_KIND, user_id, created_user
                ):
                    self._write_entity_tx(
                        conn, TOPUP_FAILURE_NOTICE_KIND, workspace_id, updated_notice
                    )
                    return claim
            else:
                raise StoreConflict("topup failure email row kept vanishing between insert and read")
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
            self._write_entity_tx(conn, TOPUP_FAILURE_NOTICE_KIND, workspace_id, updated_notice)
            self._write_entity_tx(conn, TOPUP_FAILURE_EMAIL_USER_KIND, user_id, updated_user)
            return claim

        return self._run_transaction(txn)

    def release_topup_failure_email_claim(
        self,
        workspace_id: str,
        user_id: str,
        payment_intent_id: str,
        *,
        claim_token: str,
        previous_last_sent_at: str | None,
    ) -> None:
        def txn(conn: Any) -> None:
            notice = self._read_entity_tx(
                conn,
                TOPUP_FAILURE_NOTICE_KIND,
                workspace_id,
                TopupFailureNotice,
                for_update=True,
            )
            existing_user = self._read_entity_tx(
                conn,
                TOPUP_FAILURE_EMAIL_USER_KIND,
                user_id,
                TopupFailureEmailUser,
                for_update=True,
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
                    conn, TOPUP_FAILURE_NOTICE_KIND, workspace_id, updated_notice
                )
            if updated_user is not None:
                self._write_entity_tx(
                    conn, TOPUP_FAILURE_EMAIL_USER_KIND, user_id, updated_user
                )

        self._run_transaction(txn)

    # Gateway authorizations -------------------------------------------------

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
        """Record an authorization, deduplicating on the idempotency key.

        The idempotency index is a SEPARATE entity inserted with
        insert-once semantics, so two concurrent identical requests cannot
        both create an authorization: the loser reads the winner's row and
        returns it. That matters because an authorization holds a credit
        reservation — duplicating one double-holds the customer's money.

        `deferred_cap_microdollars` turns this into the admission point for
        deferred spend: the outstanding counter is incremented by the estimate
        under a conditional UPDATE **in this same transaction**, and
        DeferredSettlementCapReached is raised if the cap refuses. Both
        properties matter. In-transaction means an idempotent replay — which
        returns the existing authorization and writes nothing — cannot
        double-count the estimate, and a cap refusal cannot leave an orphaned
        authorization behind. Conditional means the cap is a real bound rather
        than advice: authorize-to-settle spans a whole provider stream, so N
        concurrent requests reading one stale total would every one of them
        admit.
        """
        authorization = GatewayAuthorization(
            id=authorization_id or f"gwauth_{uuid.uuid4().hex}",
            workspace_id=workspace_id,
            key_hash=key_hash,
            model_id=model_id,
            provider=provider,
            usage_type=cast(Any, usage_type),
            estimated_microdollars=estimated_microdollars,
            credit_reservation_id=credit_reservation_id,
            key_reserved_microdollars=key_reserved_microdollars,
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
            settlement=settlement,
            expires_at=expires_at,
            invocation_nonce=invocation_nonce,
            gateway_request_id=gateway_request_id,
        )
        if created_at is not None:
            # The caller's instant, which priced the request; settlement
            # prices at it.
            authorization.created_at = created_at

        from trusted_router.storage_legacy_trust import (
            BillingPausedError,
            postgres_pause,
            reject_postgres_reservation,
        )

        def create(conn: Any) -> GatewayAuthorization | None:
            armed = trust_program_armed(self)
            paused, epoch = postgres_pause(conn, workspace_id) if armed else (False, None)
            pointer_id = _gateway_idempotency_id(workspace_id, key_hash, idempotency_key) if idempotency_key else None
            prior = self._read_entity_tx(conn, _GATEWAY_IDEMPOTENCY_KIND, pointer_id, dict, for_update=armed) if pointer_id else None
            if prior and prior.get("authorization_id"):
                existing = self._read_entity_tx(conn, _GATEWAY_AUTHORIZATION_KIND, str(prior["authorization_id"]), GatewayAuthorization)
                if existing is not None:
                    return existing
            reservation = self._read_entity_tx(conn, _RESERVATION_KIND, credit_reservation_id, Reservation) if credit_reservation_id is not None else None
            if reservation is not None and (
                reservation.workspace_id != workspace_id or reservation.key_hash != key_hash
            ):
                raise ValueError("credit reservation belongs to another caller")
            if armed:
                if prior and prior.get("reason") == "billing_paused":
                    return None
                observed = self._read_entity_tx(conn, "reservation_pause_epoch", credit_reservation_id, dict) if credit_reservation_id else None
                if paused or (expected_pause_epoch is not None and expected_pause_epoch != epoch) or (credit_reservation_id and int((observed or {}).get("pause_epoch") or 0) != epoch):
                    if credit_reservation_id:
                        reject_postgres_reservation(conn, self, credit_reservation_id)
                    from trusted_router.storage_legacy_trust import legacy_key_hold

                    hold = (
                        legacy_key_hold(
                            self._read_entity_tx(conn, "api_key", key_hash, ApiKey, for_update=True),
                            estimated_microdollars, usage_type,
                        )
                        if key_reserved_microdollars is None
                        else authorization.frozen_key_hold_microdollars()
                    )
                    self._release_key_hold_tx(conn, key_hash, hold, usage_type=usage_type, window_amount=0)
                    if pointer_id:
                        self._write_entity_tx(conn, _GATEWAY_IDEMPOTENCY_KIND, pointer_id, {"reason": "billing_paused"})
                    return None
            if idempotency_key:
                index_id = _gateway_idempotency_id(workspace_id, key_hash, idempotency_key)
                won = self._insert_entity_once_tx(
                    conn,
                    _GATEWAY_IDEMPOTENCY_KIND,
                    index_id,
                    {"authorization_id": authorization.id},
                )
                if not won:
                    pointer = self._read_entity_tx(conn, _GATEWAY_IDEMPOTENCY_KIND, index_id, dict)
                    existing_id = str((pointer or {}).get("authorization_id") or "")
                    existing = (
                        self._read_entity_tx(
                            conn, _GATEWAY_AUTHORIZATION_KIND, existing_id, GatewayAuthorization
                        )
                        if existing_id
                        else None
                    )
                    if existing is not None:
                        return existing
                    # Index row without its authorization: a create that died
                    # between the two writes. Fall through and take ownership
                    # rather than failing the request forever.
                    self._write_entity_tx(
                        conn,
                        _GATEWAY_IDEMPOTENCY_KIND,
                        index_id,
                        {"authorization_id": authorization.id},
                    )
            if deferred_cap_microdollars is not None:
                self._reserve_deferred_outstanding_tx(
                    conn,
                    workspace_id,
                    estimated_microdollars,
                    cap_microdollars=deferred_cap_microdollars,
                )
            self._write_entity_tx(
                conn, _GATEWAY_AUTHORIZATION_KIND, authorization.id, authorization
            )
            return authorization

        result = self._run_transaction(create)
        if result is None:
            raise BillingPausedError()
        return result

    def get_gateway_authorization(self, authorization_id: str) -> GatewayAuthorization | None:
        return self._read_entity(
            _GATEWAY_AUTHORIZATION_KIND, authorization_id, GatewayAuthorization
        )

    def get_gateway_authorization_by_gateway_request_id(
        self, gateway_request_id: str
    ) -> GatewayAuthorization | None:
        def read(conn: Any) -> GatewayAuthorization | None:
            rows = conn.execute(
                "SELECT body FROM tr_entities "
                "WHERE kind = %s AND body ->> 'gateway_request_id' = %s "
                "ORDER BY id LIMIT 2",
                (_GATEWAY_AUTHORIZATION_KIND, gateway_request_id),
            ).fetchall()
            if not rows:
                return None
            if len(rows) > 1:
                raise AmbiguousGatewayRequestId(
                    "multiple authorizations share the gateway request id"
                )
            raw = rows[0][0]
            data = json.loads(raw) if isinstance(raw, str) else dict(raw)
            known = {field.name for field in dataclasses.fields(GatewayAuthorization)}
            return GatewayAuthorization(**{key: value for key, value in data.items() if key in known})

        return self._run_transaction(read)

    def get_gateway_authorization_by_idempotency_key(
        self,
        workspace_id: str,
        key_hash: str,
        idempotency_key: str,
    ) -> GatewayAuthorization | None:
        pointer = self._read_entity(
            _GATEWAY_IDEMPOTENCY_KIND,
            _gateway_idempotency_id(workspace_id, key_hash, idempotency_key),
            dict,
        )
        if trust_program_armed(self) and pointer and pointer.get("reason") == "billing_paused":
            from trusted_router.storage_legacy_trust import BillingPausedError
            raise BillingPausedError()
        authorization_id = str((pointer or {}).get("authorization_id") or "")
        if not authorization_id:
            return None
        return self.get_gateway_authorization(authorization_id)

    def mark_gateway_authorization_settled(self, authorization_id: str) -> None:
        self._not_implemented("mark_gateway_authorization_settled")

    def finalize_gateway_authorization(
        self,
        authorization_id: str,
        *,
        success: bool,
        actual_microdollars: int,
        selected_usage_type: UsageType | str,
        generation: Generation | None = None,
    ) -> bool:
        """Settle a gateway authorization exactly once, in ONE transaction.

        Mirrors the Spanner/InMemory contract: release the credit hold,
        release the key-limit hold, book usage, and mark the authorization
        settled together. Returns True when this call did the work, False
        when it was already finalized.

        Exactly-once comes from an insert-once finalization marker keyed by
        authorization id, the same primitive the reservation path uses. A
        settle that is retried after a timeout MUST NOT release the hold
        twice — doing so hands the customer free headroom and corrupts the
        balance, which is the one failure mode money code cannot have.
        """

        def finalize(conn: Any) -> bool:
            authorization = self._read_entity_tx(
                conn,
                _GATEWAY_AUTHORIZATION_KIND,
                authorization_id,
                GatewayAuthorization,
            )
            if authorization is None:
                return False

            won = self._insert_entity_once_tx(
                conn,
                _GATEWAY_FINALIZATION_KIND,
                authorization_id,
                {
                    "success": success,
                    "actual_microdollars": actual_microdollars,
                },
            )
            if not won:
                # Already finalized by a concurrent or earlier call.
                return False

            booked = max(0, int(actual_microdollars)) if success else 0
            external = authorization.rampart_external_usage(success, selected_usage_type, generation)
            book_to_byok = _is_byok(selected_usage_type) and external is None
            def book_external_usage() -> None:
                if not external:
                    return
                # Same finalization marker and transaction as the fee; no second hold.
                self._release_key_hold_tx(
                    conn, authorization.key_hash, 0, usage_type=UsageType.BYOK,
                    window_amount=external, window_is_byok=True,
                )
                conn.execute(
                    "UPDATE tr_key_limit SET byok_usage = byok_usage + %s, updated_at = CURRENT_TIMESTAMP"
                    " WHERE key_hash = %s AND shard = 0",
                    (_int8_param(external), authorization.key_hash), prepare=False,
                )

            # 0. DEFERRED settlement: the spend is debt to the home plane's
            #    ledger, not a debit against this plane's balance. The
            #    decision was made at authorize and STORED — re-deriving it
            #    here from key state would read a record that can change
            #    between authorize and settle.
            #
            #    The outbox insert is gated on having WON the finalization
            #    marker above, so a redelivered settle cannot enqueue a second
            #    row for the same authorization; the marker and the row commit
            #    in this one transaction, so the debt can never exist without
            #    its usage record or vice versa.
            if authorization.settlement == _DEFERRED_HOME_SETTLEMENT:
                # A BYOK-selected settle owes home NOTHING: the customer's own
                # provider key paid for the tokens. Mixed candidate lists make
                # this reachable — authorize went deferred because the CREDITS
                # candidates needed money the local plane doesn't hold, but
                # the enclave was still free to pick a BYOK endpoint. Debiting
                # home's ledger for spend the customer already paid a provider
                # for would charge them twice.
                owes_home = 0 if book_to_byok else booked
                if owes_home:
                    conn.execute(
                        "INSERT INTO tr_home_settlement_outbox"
                        "   (authorization_id, workspace_id, cost_microdollars,"
                        "    state, attempts, enqueued_at, updated_at)"
                        " VALUES (%s, %s, %s, 'pending', 0,"
                        "         CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
                        " ON CONFLICT (authorization_id) DO NOTHING",
                        (authorization_id, authorization.workspace_id, owes_home),
                        prepare=False,
                    )
                # True up the counter to the FROZEN debt. Authorize admitted
                # the estimate; a failed request or a BYOK-selected one owes
                # nothing and hands the whole estimate back, which is why this
                # is a signed delta rather than an increment.
                self._adjust_deferred_outstanding_tx(
                    conn,
                    authorization.workspace_id,
                    owes_home - int(authorization.estimated_microdollars),
                )
                self._release_key_hold_tx(
                    conn,
                    authorization.key_hash,
                    self._recorded_key_hold(conn, authorization),
                    # The hold was reserved under the AUTHORIZE-time type
                    # (Credits whenever a credit candidate existed) — release
                    # under the same type, or an include_byok=false key whose
                    # request settled on a BYOK endpoint strands its hold
                    # forever. The window contribution keys off what was
                    # actually SELECTED.
                    usage_type=authorization.usage_type,
                    window_amount=booked,
                    window_is_byok=book_to_byok,
                )
                if booked:
                    column = "byok_usage" if book_to_byok else "usage"
                    conn.execute(
                        f"UPDATE tr_key_limit SET {column} = {column} + %s"  # noqa: S608
                        " , updated_at = CURRENT_TIMESTAMP"
                        " WHERE key_hash = %s AND shard = 0",
                        (_int8_param(booked), authorization.key_hash),
                        prepare=False,
                    )
                if generation is not None:
                    book_external_usage()
                    self._write_entity_tx(conn, "generation", generation.id, generation)
                    if self._operational_analytics_outbox is not None:
                        self._operational_analytics_outbox.enqueue_activity_tx(conn, generation)
                authorization.record_finalization(
                    success=success,
                    actual_microdollars=actual_microdollars,
                    selected_usage_type=selected_usage_type,
                    generation=generation,
                )
                # Clearing the expiry is what takes this row out of the
                # reaper's scan: settled work is no longer reclaimable, and
                # leaving a past expires_at behind would make every future
                # reap pass re-examine rows it can never act on.
                authorization.expires_at = None
                self._write_entity_tx(
                    conn, _GATEWAY_AUTHORIZATION_KIND, authorization_id, authorization
                )
                return True

            # 1. Credit hold: release the reservation, book actual spend.
            #
            # UPSERT, not UPDATE. reserve() proved the balance row existed at
            # authorize time, but retention jobs and cleanup can remove rows
            # between reserve and settle, and a plain UPDATE matches zero rows
            # SILENTLY: the spend vanishes while the authorization is marked
            # settled. Recreating the row (zero credits, so the balance goes
            # negative) keeps the ledger honest — a negative balance is a
            # visible, billable fact; a missing debit is invisible forever.
            #
            # The same reasoning covers a vanished reservation ENTITY: only
            # the release amount depends on it, so its absence must not skip
            # the booking. Nothing is released (the reserved counter on a
            # recreated row is already zero) and the anomaly is logged.
            if authorization.credit_reservation_id:
                reservation = self._read_entity_tx(
                    conn, _RESERVATION_KIND, authorization.credit_reservation_id, Reservation
                )
                release = reservation.amount_microdollars if reservation is not None else 0
                if reservation is None:
                    log.error(
                        "finalize %s: reservation %s entity is gone; booking "
                        "%s microdollars of usage without a release",
                        authorization_id,
                        authorization.credit_reservation_id,
                        booked,
                    )
                cursor = conn.execute(
                    "INSERT INTO tr_credit_balance"
                    "   (workspace_id, shard, total_usage, updated_at)"
                    " VALUES (%s, 0, %s, CURRENT_TIMESTAMP)"
                    " ON CONFLICT (workspace_id, shard) DO UPDATE SET"
                    "   reserved = GREATEST(tr_credit_balance.reserved - %s, 0)"
                    " , total_usage = tr_credit_balance.total_usage"
                    "     + EXCLUDED.total_usage"
                    " , updated_at = CURRENT_TIMESTAMP",
                    (
                        authorization.workspace_id,
                        booked,
                        release,
                    ),
                    prepare=False,
                )
                if cursor.rowcount != 1:
                    # An upsert cannot miss; if it ever does, that is a driver
                    # or dialect regression and it must fail the settle loudly
                    # rather than repeat the silent-vanish this block fixes.
                    raise RuntimeError(
                        f"finalize {authorization_id}: balance upsert affected "
                        f"{cursor.rowcount} rows for workspace "
                        f"{authorization.workspace_id}"
                    )
                self._insert_entity_once_tx(
                    conn,
                    _RESERVATION_FINALIZATION_KIND,
                    authorization.credit_reservation_id,
                    {
                        "actual_microdollars": booked,
                        "operation": "gateway_finalize",
                    },
                )

            # 2. Key-limit hold: release, and roll the windows by actual spend.
            #    Reuses the same lazy-window rules as settle_key_limit.
            #
            #    Released under the AUTHORIZE-time type, not the selected one.
            #    They differ on a mixed Credits/BYOK authorization (the hold
            #    is Credits-typed whenever any credit candidate existed, but
            #    the enclave may select a BYOK endpoint), and passing the
            #    selected type made _release_key_hold_tx's early-return skip
            #    the release entirely on include_byok=false keys — reserved
            #    stranded forever, the key's cap shrinking with every mixed
            #    request that landed on BYOK. Only the WINDOW contribution
            #    keys off what was actually selected.
            self._release_key_hold_tx(
                conn,
                authorization.key_hash,
                self._recorded_key_hold(conn, authorization),
                usage_type=authorization.usage_type,
                window_amount=booked,
                window_is_byok=book_to_byok,
            )

            # 3. Lifetime key usage. settle_key_limit deliberately does NOT
            #    book this (add_generation owns it on other backends); here
            #    the gateway finalize is that owner.
            if booked:
                column = "byok_usage" if book_to_byok else "usage"
                conn.execute(
                    f"UPDATE tr_key_limit SET {column} = {column} + %s"  # noqa: S608
                    " , updated_at = CURRENT_TIMESTAMP"
                    " WHERE key_hash = %s AND shard = 0",
                    (_int8_param(booked), authorization.key_hash),
                    prepare=False,
                )

            # 4. Generation metadata, when the caller supplied one, plus the
            #    ClickHouse delivery intent for it. The outbox row rides the
            #    SAME transaction as the money and the generation record, so
            #    the activity stream cannot disagree with the ledger: either
            #    both commit or neither does. ClickHouse is never in this
            #    transaction — only the durable intent to deliver to it.
            if generation is not None:
                book_external_usage()
                self._write_entity_tx(conn, "generation", generation.id, generation)
                if self._operational_analytics_outbox is not None:
                    self._operational_analytics_outbox.enqueue_activity_tx(conn, generation)

            # 5. Mark settled.
            authorization.record_finalization(
                success=success,
                actual_microdollars=actual_microdollars,
                selected_usage_type=selected_usage_type,
                generation=generation,
            )
            self._write_entity_tx(
                conn, _GATEWAY_AUTHORIZATION_KIND, authorization_id, authorization
            )
            return True

        return self._run_transaction(finalize)

    def reap_expired_deferred_authorizations(self, *, limit: int = 100) -> dict[str, int]:
        """Reclaim deferred authorizations whose settle never arrived.

        WHY THIS IS PART OF THE FEATURE, not a follow-up: the enclave dying
        between authorize and settle is the most ROUTINE failure there is —
        every deploy does it — and this plane has no other sweeper (Spanner's
        reap_expired_reservations is Spanner-only). Without this, each
        abandoned authorization leaks its estimate into the outstanding
        counter permanently; once the leaks reach the cap, every subsequent
        CREDITS request for that workspace 402s forever, on a healthy plane,
        with home back up and no way to recover. A bound meant to protect the
        home ledger would become a self-inflicted, unrecoverable outage.

        Reaping claims the SAME insert-once finalization marker that settle
        claims, so reaper-vs-late-settle is first-writer-wins and never both.
        A late settle that loses simply returns False, exactly like a
        redelivered settle does today.
        """
        now = iso_now()

        def reap(conn: Any) -> dict[str, int]:
            # `expires_at IS NOT NULL` is the "still outstanding" predicate:
            # settling a deferred authorization CLEARS it (see finalize), so
            # this needs no boolean comparison. That matters beyond taste —
            # `body ->> 'settled'` yields the text 'false' on Postgres and the
            # integer 0 on SQLite, so a predicate written against one dialect
            # silently matches nothing on the other, and a reaper that matches
            # nothing looks exactly like a reaper with nothing to do.
            rows = conn.execute(
                "SELECT id FROM tr_entities"
                " WHERE kind = %s"
                "   AND body ->> 'settlement' = %s"
                "   AND body ->> 'expires_at' IS NOT NULL"
                "   AND body ->> 'expires_at' < %s"
                " ORDER BY id"
                " LIMIT %s",
                (
                    _GATEWAY_AUTHORIZATION_KIND,
                    _DEFERRED_HOME_SETTLEMENT,
                    now,
                    int(limit),
                ),
                prepare=False,
            ).fetchall()

            reaped = 0
            skipped_settled = 0
            for (authorization_id,) in rows:
                authorization = self._read_entity_tx(
                    conn,
                    _GATEWAY_AUTHORIZATION_KIND,
                    str(authorization_id),
                    GatewayAuthorization,
                )
                if authorization is None or authorization.settled:
                    continue
                # OUTBOX-GUARDED, ported from the Spanner reaper: an
                # authorization whose settle already enqueued its debt must
                # never be reaped. Reaping it would hand back an estimate that
                # settle has already trued up, double-crediting the counter.
                enqueued = conn.execute(
                    "SELECT 1 FROM tr_home_settlement_outbox WHERE authorization_id = %s",
                    (str(authorization_id),),
                    prepare=False,
                ).fetchone()
                if enqueued is not None:
                    skipped_settled += 1
                    continue
                won = self._insert_entity_once_tx(
                    conn,
                    _GATEWAY_FINALIZATION_KIND,
                    str(authorization_id),
                    {"success": False, "actual_microdollars": 0, "operation": "reap"},
                )
                if not won:
                    # A settle is committing concurrently, or already did.
                    skipped_settled += 1
                    continue
                self._adjust_deferred_outstanding_tx(
                    conn,
                    authorization.workspace_id,
                    -int(authorization.estimated_microdollars),
                )
                self._release_key_hold_tx(
                    conn,
                    authorization.key_hash,
                    self._recorded_key_hold(conn, authorization),
                    usage_type=authorization.usage_type,
                    window_amount=0,
                )
                authorization.record_finalization(
                    success=False,
                    actual_microdollars=0,
                    selected_usage_type=authorization.usage_type,
                    generation=None,
                )
                authorization.expires_at = None
                self._write_entity_tx(
                    conn,
                    _GATEWAY_AUTHORIZATION_KIND,
                    str(authorization_id),
                    authorization,
                )
                reaped += 1
            return {
                "examined": len(rows),
                "reaped": reaped,
                "skipped_settled": skipped_settled,
            }

        return self._run_transaction(reap)

    # Generations + activity -------------------------------------------------

    def add_generation(self, generation: Generation) -> None:
        self._not_implemented("add_generation")

    def record_prepaid_generation(self, generation: Generation) -> bool:
        """``Store.record_prepaid_generation`` on PostgreSQL.

        The insert-once of the generation entity decides: only when it
        inserted is the Activity row queued, in the same transaction, so a
        replay queues nothing even after the drain deleted the first row.
        """
        # From here on generation is the fresh record; the caller's object is out of reach.
        generation = checked_prepaid_generation(generation)

        def operation(conn: Any) -> bool:
            if not self._insert_entity_once_tx(conn, "generation", generation.id, generation):
                return False
            if self._operational_analytics_outbox is not None:
                self._operational_analytics_outbox.enqueue_activity_tx(conn, generation)
            return True

        return self._run_transaction(operation)

    def record_client_events_batch(self, payload: dict[str, Any]) -> None:
        outbox = self._operational_analytics_outbox
        if outbox is None:
            log.warning(
                "postgres.client_events_outbox_disabled_drop",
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
                    "postgres.client_events_duplicate",
                    extra={
                        "tenant": str(payload["tenant_id"])[:12],
                        "batch_id": payload["batch_id"],
                    },
                )
                return
            log.exception(
                "postgres.client_events_enqueue_failed",
                extra={
                    "tenant": str(payload["tenant_id"])[:12],
                    "batch_id": payload["batch_id"],
                    "error_class": type(exc).__name__,
                },
            )
            raise

    def record_provider_benchmark(self, sample: ProviderBenchmarkSample) -> None:
        # indexed_at = created_at lets provider_route_benchmark_samples bound
        # its read with tr_entities_recent (kind, indexed_at, id). Rows written
        # before this column was set are filled by
        # backfill_provider_benchmark_indexed_at_page.
        self._run_transaction(
            lambda conn: self._write_indexed_entity_tx(
                conn,
                "provider_benchmark",
                sample.id,
                sample,
                indexed_at=sample.created_at,
            )
        )

    def backfill_provider_benchmark_indexed_at_page(
        self,
        *,
        after: str | None = None,
        limit: int = 500,
    ) -> list[str]:
        """Set indexed_at on one bounded page of legacy provider_benchmark rows.

        Returns the ids examined in this page, in id order; the last one is
        the cursor for the next page. indexed_at is set to created_at parsed by
        _parse_timestamp, the parser record_provider_benchmark uses: no offset
        is read as UTC, and digits beyond microseconds are dropped. A row whose
        created_at does not parse or has no UTC representation keeps a NULL
        indexed_at and is still returned, so the cursor moves past it.
        """

        bounded = max(1, min(limit, 1_000))

        def operation(conn: Any) -> list[str]:
            rows = conn.execute(
                "SELECT id, body ->> 'created_at' FROM tr_entities "
                "WHERE kind = 'provider_benchmark' AND id > %s AND indexed_at IS NULL "
                "ORDER BY id LIMIT %s FOR UPDATE",
                (after or "", bounded),
            ).fetchall()
            examined: list[str] = []
            for entity_id, created_at in rows:
                examined.append(str(entity_id))
                try:
                    stamp = _parse_timestamp(str(created_at))
                except (ValueError, OverflowError):
                    continue
                conn.execute(
                    "UPDATE tr_entities SET indexed_at = %s "
                    "WHERE kind = 'provider_benchmark' AND id = %s AND indexed_at IS NULL",
                    (stamp, str(entity_id)),
                )
            return examined

        return self._run_transaction(operation)

    def provider_benchmark_samples(
        self,
        *,
        date: str | None = None,
        provider: str | None = None,
        model: str | None = None,
        limit: int = 1000,
    ) -> list[ProviderBenchmarkSample]:
        date_pattern = None if date is None else f"{date}%"

        def list_samples(conn: Any) -> list[ProviderBenchmarkSample]:
            rows = conn.execute(
                "SELECT body FROM tr_entities "
                "WHERE kind = 'provider_benchmark' "
                "AND (%s::text IS NULL OR body ->> 'created_at' LIKE %s) "
                "AND (%s::text IS NULL OR body ->> 'provider' = %s) "
                "AND (%s::text IS NULL OR body ->> 'model' = %s) "
                "ORDER BY body ->> 'created_at' DESC, id DESC "
                "LIMIT %s",
                (
                    date_pattern,
                    date_pattern,
                    provider,
                    provider,
                    model,
                    model,
                    max(0, int(limit)),
                ),
            ).fetchall()
            samples: list[ProviderBenchmarkSample] = []
            for row in rows:
                raw = row[0]
                data = json.loads(raw) if isinstance(raw, str) else dict(raw)
                known = {field.name for field in dataclasses.fields(ProviderBenchmarkSample)}
                samples.append(
                    ProviderBenchmarkSample(
                        **{key: value for key, value in data.items() if key in known}
                    )
                )
            return samples

        return self._run_transaction(list_samples)

    def provider_balanced_benchmark_samples(
        self,
        *,
        cutoff: str | None,
        per_provider_limit: int,
        limit: int,
    ) -> list[ProviderBenchmarkSample]:
        if limit <= 0 or per_provider_limit <= 0:
            return []

        def list_samples(conn: Any) -> list[ProviderBenchmarkSample]:
            # Public pages must not run one historical JSON scan per provider.
            # Range-seek the recent index once, then cap each provider fairly.
            window = " AND indexed_at >= %s::timestamptz" if cutoff is not None else ""
            params: tuple[Any, ...] = (
                (_timestamp_string(cutoff),) if cutoff is not None else ()
            )
            rows = conn.execute(
                "WITH ranked AS ("  # noqa: S608 - fixed predicate; all values are bound.
                "SELECT body, id, indexed_at, ROW_NUMBER() OVER ("
                "PARTITION BY body ->> 'provider' "
                "ORDER BY indexed_at DESC, id DESC"
                ") AS provider_rank FROM tr_entities "
                "WHERE kind = 'provider_benchmark'"
                + window
                + ") SELECT body FROM ranked WHERE provider_rank <= %s "
                "ORDER BY indexed_at DESC, id DESC LIMIT %s",
                (*params, per_provider_limit, limit),
            ).fetchall()
            known = {field.name for field in dataclasses.fields(ProviderBenchmarkSample)}
            samples: list[ProviderBenchmarkSample] = []
            for row in rows:
                raw = row[0]
                data = json.loads(raw) if isinstance(raw, str) else dict(raw)
                samples.append(ProviderBenchmarkSample(
                    **{key: value for key, value in data.items() if key in known}
                ))
            return samples

        return self._run_transaction(list_samples)

    def provider_route_benchmark_samples(
        self,
        *,
        cutoff: str,
        per_route_limit: int,
        limit: int,
    ) -> list[ProviderBenchmarkSample]:
        def list_samples(conn: Any) -> list[ProviderBenchmarkSample]:
            # The window is kind plus a range on indexed_at (= created_at), the
            # leading columns of tr_entities_recent (kind, indexed_at, id); no
            # JSON timestamp is parsed. Rows whose indexed_at is NULL (written
            # before record_provider_benchmark set it) are outside the window
            # until provider_benchmark_backfill_cli fills them.
            rows = conn.execute(
                "WITH ranked AS ("
                "SELECT body, id, indexed_at, ROW_NUMBER() OVER ("
                "PARTITION BY body ->> 'provider', body ->> 'model' "
                "ORDER BY indexed_at DESC, id DESC"
                ") AS route_rank FROM tr_entities "
                "WHERE kind = 'provider_benchmark' "
                "AND indexed_at >= %s::timestamptz "
                "AND body ->> 'source' = 'synthetic'"
                ") SELECT body FROM ranked WHERE route_rank <= %s "
                "ORDER BY indexed_at DESC, id DESC "
                "LIMIT %s",
                (_timestamp_string(cutoff), max(1, per_route_limit), max(1, limit)),
            ).fetchall()
            samples: list[ProviderBenchmarkSample] = []
            known = {field.name for field in dataclasses.fields(ProviderBenchmarkSample)}
            for row in rows:
                raw = row[0]
                data = json.loads(raw) if isinstance(raw, str) else dict(raw)
                samples.append(
                    ProviderBenchmarkSample(
                        **{key: value for key, value in data.items() if key in known}
                    )
                )
            return samples

        return self._run_transaction(list_samples)

    def provider_account_refusal_samples(
        self,
        *,
        cutoff: str,
        per_route_limit: int,
        limit: int,
    ) -> list[ProviderBenchmarkSample]:
        def list_refusals(conn: Any) -> list[ProviderBenchmarkSample]:
            # Same bounded window as provider_route_benchmark_samples: kind plus
            # a range on indexed_at, the leading columns of tr_entities_recent.
            # Probe samples only here. This backend records a successful organic
            # request as a generation row, not a provider_benchmark row, so its
            # organic recoveries are invisible to this read; counting organic
            # refusals without them would alert on a provider that already
            # recovered. Probes carry both outcomes. A route with one 401/403
            # in the window returns its newest probe Credits samples whatever
            # their outcome; the per-route cap keeps a busy route from
            # crowding out a quiet one.
            rows = conn.execute(
                "WITH organic AS ("
                "SELECT body, id, indexed_at FROM tr_entities "
                "WHERE kind = 'provider_benchmark' "
                "AND indexed_at >= %s::timestamptz "
                "AND body ->> 'source' = 'synthetic' "
                "AND body ->> 'usage_type' = 'Credits'"
                "), refused AS ("
                "SELECT DISTINCT body ->> 'provider' AS provider, body ->> 'model' AS model "
                "FROM organic WHERE body ->> 'error_status' IN ('401', '403')"
                "), ranked AS ("
                "SELECT organic.body, organic.id, organic.indexed_at, ROW_NUMBER() OVER ("
                "PARTITION BY organic.body ->> 'provider', organic.body ->> 'model' "
                "ORDER BY organic.indexed_at DESC, organic.id DESC) AS route_rank "
                "FROM organic JOIN refused "
                "ON refused.provider = organic.body ->> 'provider' "
                "AND refused.model = organic.body ->> 'model'"
                ") SELECT body FROM ranked WHERE route_rank <= %s "
                "ORDER BY indexed_at DESC, id DESC LIMIT %s",
                (_timestamp_string(cutoff), max(1, per_route_limit), max(1, limit)),
            ).fetchall()
            known = {field.name for field in dataclasses.fields(ProviderBenchmarkSample)}
            samples: list[ProviderBenchmarkSample] = []
            for row in rows:
                raw = row[0]
                data = json.loads(raw) if isinstance(raw, str) else dict(raw)
                samples.append(
                    ProviderBenchmarkSample(
                        **{key: value for key, value in data.items() if key in known}
                    )
                )
            return samples

        return self._run_transaction(list_refusals)

    def record_synthetic_probe_sample(self, sample: SyntheticProbeSample) -> None:
        def record(conn: Any) -> None:
            self._write_indexed_entity_tx(
                conn,
                "synthetic_probe",
                sample.id,
                sample,
                indexed_at=sample.created_at,
                index_date=sample.created_at[:10],
                index_target=sample.target,
                index_probe_type=sample.probe_type,
                index_monitor_region=sample.monitor_region,
            )
            # Delivery intent commits with the sample. The Spanner path
            # enqueues best-effort in a SEPARATE transaction and logs when
            # that fails, because its sample write is not one transaction;
            # here the whole record IS one transaction, so the stronger
            # guarantee is free and a probe can never be recorded without
            # its status event.
            if self._operational_analytics_outbox is not None:
                self._operational_analytics_outbox.enqueue_synthetic_tx(conn, sample)
            for period, component in sample_rollup_ids(sample):
                update = new_rollup_for_sample(
                    sample,
                    period=period,
                    component=component,
                )
                marker_id = f"{update.id}:{sample.id}"
                if not self._insert_entity_once_tx(
                    conn,
                    "synthetic_rollup_seen",
                    marker_id,
                    {"seen": True},
                ):
                    continue
                if self._insert_indexed_entity_once_tx(
                    conn,
                    "synthetic_rollup",
                    update.id,
                    update,
                    indexed_at=update.period_start,
                    index_period=update.period,
                ):
                    continue
                existing = self._read_entity_tx(
                    conn,
                    "synthetic_rollup",
                    update.id,
                    SyntheticRollup,
                    for_update=True,
                )
                if existing is None:
                    raise StoreConflict("Synthetic rollup disappeared during update")
                compact_rollup(existing)
                apply_sample_to_rollup(existing, sample)
                self._write_indexed_entity_tx(
                    conn,
                    "synthetic_rollup",
                    existing.id,
                    existing,
                    indexed_at=existing.period_start,
                    index_period=existing.period,
                )

        self._run_transaction(record)

    def synthetic_probe_samples(
        self,
        *,
        date: str | None = None,
        target: str | None = None,
        probe_type: str | None = None,
        monitor_region: str | None = None,
        limit: int = 1000,
    ) -> list[SyntheticProbeSample]:
        def list_samples(conn: Any) -> list[SyntheticProbeSample]:
            # Bounded on BOTH sides. The lower bound is retention; the
            # upper bound keeps future-dated poison out of every read:
            # indexed_at = sample.created_at, ORDER BY indexed_at DESC —
            # so without the upper bound a single year-7748 fixture row
            # sorts first in every response forever, and retention (a
            # lower bound) never expires it.
            predicates = [
                "kind = %s",
                "indexed_at >= %s",
                "indexed_at <= %s",
            ]
            params: list[Any] = [
                "synthetic_probe",
                utcnow() - dt.timedelta(days=RAW_SYNTHETIC_RETENTION_DAYS),
                utcnow() + dt.timedelta(seconds=FUTURE_SAMPLE_SKEW_SECONDS),
            ]
            if date is not None:
                predicates.append("index_date = %s")
                params.append(date)
            if target is not None:
                predicates.append("index_target = %s")
                params.append(target)
            if probe_type is not None:
                predicates.append("index_probe_type = %s")
                params.append(probe_type)
            if monitor_region is not None:
                predicates.append("index_monitor_region = %s")
                params.append(monitor_region)
            params.append(max(0, int(limit)))
            query = (
                "SELECT body FROM tr_entities WHERE "  # noqa: S608 - fixed predicates.
                + " AND ".join(predicates)
                + " ORDER BY indexed_at DESC, id DESC LIMIT %s"
            )
            rows = conn.execute(query, params).fetchall()
            return [_dataclass_from_json(row[0], SyntheticProbeSample) for row in rows]

        return self._run_transaction(list_samples)

    def operational_analytics_outbox_freshness(self) -> OutboxFreshness:
        """The age of the oldest row the drain has not delivered yet.

        This is the AWS and Azure answer, and it is the one the outage of
        2026-08-02..17 needed: on AWS-EU the outbox held 470,370 rows and the
        only process that could have said so had never been installed. The
        control plane already holds the DSQL connection, so publishing this
        costs one index seek behind the status cache and needs no new IAM, no
        new unit, and no reachability into the VPC.

        BOUNDED ON BOTH AXES, the same way `readiness_check` above is, and for
        a sharper reason: this read sits on the PUBLIC /status.json build path,
        inside an async handler. A blocking call there does not tie up one
        worker thread, it stops the event loop, so an unbounded wait on a hung
        DSQL cluster would take the status page -- and every other request this
        process is serving -- down with it. Two separate waits have to be
        capped, because either one alone is unbounded:

        * `connection(timeout=)`  -- the wait for a pool slot. An exhausted or
          unreachable pool blocks here having issued no SQL at all, so a
          statement timeout never gets the chance to fire.
        * `SET LOCAL statement_timeout` -- the server-side cap on the query,
          which is what covers a connection that is up but a cluster that is
          not answering.

        Deliberately NOT run through `_run_transaction`: that retries
        serialization failures, and a retry loop is the one thing that turns a
        bounded read back into an unbounded one.

        Every failure -- timeout included -- degrades to `unreachable`. It must
        never raise: the caller publishes this section unconditionally, and an
        exception escaping here would drop the key, which the fleet checker
        reads as "this deployment is running code too old to publish drain
        lag" and answers by telling somebody to redeploy a healthy service.
        """
        outbox = self._operational_analytics_outbox
        if outbox is None:
            return OutboxFreshness.unavailable(BACKEND_POSTGRES, REASON_NOT_CONFIGURED)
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
            with self._pool.connection(timeout=OUTBOX_FRESHNESS_TIMEOUT_SECONDS) as conn:
                with conn.transaction():
                    self._bound_statement(conn, OUTBOX_FRESHNESS_TIMEOUT_SECONDS)
                    oldest = outbox.oldest_enqueued_at_tx(conn)
        except Exception as exc:
            log.exception(
                "postgres.operational_analytics_outbox_freshness_failed",
                extra={"error_class": type(exc).__name__, "error_message": str(exc)[:500]},
            )
            return OutboxFreshness.unavailable(BACKEND_POSTGRES, REASON_UNREACHABLE)
        return OutboxFreshness(backend=BACKEND_POSTGRES, oldest_enqueued_at=oldest)

    def synthetic_rollups(
        self,
        *,
        period: str | None = None,
        since: str | None = None,
        until: str | None = None,
        include_histograms: bool = True,
        limit: int = 1000,
    ) -> list[SyntheticRollup]:
        def list_rollups(conn: Any) -> list[SyntheticRollup]:
            predicates = [
                "kind = %s",
                "indexed_at >= %s",
            ]
            params: list[Any] = [
                "synthetic_rollup",
                _rollup_retention_cutoff(utcnow()),
            ]
            if period is not None:
                predicates.append("index_period = %s")
                params.append(period)
            if since is not None:
                predicates.append("indexed_at >= %s")
                params.append(_parse_timestamp(since))
            if until is not None:
                predicates.append("indexed_at <= %s")
                params.append(_parse_timestamp(until))
            params.append(max(0, int(limit)))
            query = (
                "SELECT body FROM tr_entities WHERE "  # noqa: S608 - fixed predicates.
                + " AND ".join(predicates)
                + " ORDER BY indexed_at DESC, id DESC LIMIT %s"
            )
            rows = conn.execute(query, params).fetchall()
            rollups = [_dataclass_from_json(row[0], SyntheticRollup) for row in rows]
            if not include_histograms:
                return [
                    dataclasses.replace(
                        rollup,
                        latency_histogram={},
                        ttfb_histogram={},
                        dns_histogram={},
                        tcp_connect_histogram={},
                        tls_handshake_histogram={},
                        gateway_processing_histogram={},
                    )
                    for rollup in rollups
                ]
            return rollups

        return self._run_transaction(list_rollups)

    def get_generation(self, generation_id: str) -> Generation | None:
        # Gateway-reachable (gateway.py:1285) on the settle REPLAY path,
        # where it decides whether a stable generation_id may be echoed back.
        # A miss simply omits the field, which is the documented behaviour
        # when no generation exists for the authorization.
        return self._read_entity("generation", generation_id, Generation)

    def activity(
        self,
        workspace_id: str,
        *,
        api_key_hash: str | None = None,
        date: str | None = None,
        tag_key: str | None = None,
        tag_value: str | None = None,
        group_by_tag: str | None = None,
    ) -> list[dict[str, Any]]:
        if self._record_read_backend != "clickhouse":
            self._not_implemented("activity")
        return super().activity(
            workspace_id,
            api_key_hash=api_key_hash,
            date=date,
            tag_key=tag_key,
            tag_value=tag_value,
            group_by_tag=group_by_tag,
        )

    def activity_events(
        self,
        workspace_id: str,
        *,
        api_key_hash: str | None = None,
        date: str | None = None,
        limit: int = 100,
        tag_key: str | None = None,
        tag_value: str | None = None,
    ) -> list[dict[str, Any]]:
        if self._record_read_backend != "clickhouse":
            self._not_implemented("activity_events")
        return super().activity_events(
            workspace_id,
            api_key_hash=api_key_hash,
            date=date,
            tag_key=tag_key,
            tag_value=tag_value,
            limit=limit,
        )

    def activity_result(
        self,
        workspace_id: str,
        *,
        api_key_hash: str | None = None,
        date: str | None = None,
        tag_key: str | None = None,
        tag_value: str | None = None,
        group_by_tag: str | None = None,
    ) -> Any:
        if self._record_read_backend != "clickhouse":
            self._not_implemented("activity_result")
        return super().activity_result(
            workspace_id,
            api_key_hash=api_key_hash,
            date=date,
            tag_key=tag_key,
            tag_value=tag_value,
            group_by_tag=group_by_tag,
        )

    def activity_events_result(
        self,
        workspace_id: str,
        *,
        api_key_hash: str | None = None,
        date: str | None = None,
        limit: int = 100,
        tag_key: str | None = None,
        tag_value: str | None = None,
    ) -> Any:
        if self._record_read_backend != "clickhouse":
            self._not_implemented("activity_events_result")
        return super().activity_events_result(
            workspace_id,
            api_key_hash=api_key_hash,
            date=date,
            tag_key=tag_key,
            tag_value=tag_value,
            limit=limit,
        )

    def activity_tag_summary(
        self,
        workspace_id: str,
        *,
        start_at: str,
        group_by: str | None = None,
        tag_key: str | None = None,
        tag_value: str | None = None,
    ) -> dict[str, Any]:
        if self._record_read_backend != "clickhouse":
            self._not_implemented("activity_tag_summary")
        return super().activity_tag_summary(
            workspace_id,
            start_at=start_at,
            group_by=group_by,
            tag_key=tag_key,
            tag_value=tag_value,
        )

    def activity_tag_events(
        self,
        workspace_id: str,
        *,
        start_at: str,
        tag_key: str,
        tag_value: str | None = None,
        limit: int = 50,
    ) -> Any:
        if self._record_read_backend != "clickhouse":
            self._not_implemented("activity_tag_events")
        return super().activity_tag_events(
            workspace_id,
            start_at=start_at,
            tag_key=tag_key,
            tag_value=tag_value,
            limit=limit,
        )

    def usage_series(
        self,
        workspace_id: str,
        *,
        window_minutes: int,
        granularity: str,
        api_key_hash: str | None = None,
        by_model: bool = False,
    ) -> dict[str, Any]:
        if self._record_read_backend != "clickhouse":
            self._not_implemented("usage_series")
        return super().usage_series(
            workspace_id,
            api_key_hash=api_key_hash,
            window_minutes=window_minutes,
            granularity=granularity,
            by_model=by_model,
        )

    def reconcile_generation_activity(
        self,
        workspace_id: str,
        *,
        date: str | None = None,
        limit: int = 1000,
    ) -> int:
        self._not_implemented("reconcile_generation_activity")

    # Rate limiting ----------------------------------------------------------

    def hit_rate_limit(
        self,
        *,
        namespace: str,
        subject: str,
        limit: int,
        window_seconds: int,
        now: dt.datetime | None = None,
    ) -> RateLimitHit:
        now = now or utcnow()
        epoch = int(now.timestamp())
        bucket = epoch // window_seconds
        # One row per subject/window configuration: PostgreSQL has no native
        # entity TTL, so creating a fresh row each minute would grow forever.
        entity_id = f"{namespace}#{subject}#{window_seconds}"
        reset_epoch = (bucket + 1) * window_seconds

        def txn(conn: Any) -> tuple[int, int]:
            # Locking a missing row does not serialize first requests. Insert
            # the counter first, then lock it, as for wallet challenge scopes.
            self._insert_entity_once_tx(conn, "rate_limit", entity_id, {"count": 0})
            row = self._read_entity_tx(
                conn, "rate_limit", entity_id, dict, for_update=True,
            )
            if row is None:
                raise RuntimeError("rate_limit_counter_missing")
            previous_bucket = int(row.get("bucket", bucket))
            if bucket < previous_bucket:
                # A slow instance's clock must never reset an active counter
                # backward or spend a second allowance for the old minute.
                return limit + 1, (previous_bucket + 1) * window_seconds
            count = int(row.get("count", 0)) + 1 if bucket == previous_bucket else 1
            self._write_entity_tx(
                conn, "rate_limit", entity_id,
                {"count": count, "bucket": bucket, "expires_at": reset_epoch},
            )
            return count, reset_epoch

        count, reset_epoch = self._run_transaction(txn)
        reset_at = dt.datetime.fromtimestamp(reset_epoch, dt.UTC).replace(microsecond=0)
        return RateLimitHit(
            allowed=count <= limit,
            limit=limit,
            remaining=max(limit - count, 0),
            reset_at=reset_at.isoformat().replace("+00:00", "Z"),
            retry_after_seconds=max(reset_epoch - epoch, 1),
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
        # One keyed upsert per subject, overwritten in place like the counters.
        row = marker_row(value, ttl_seconds, now or utcnow())
        entity_id = marker_entity_id(namespace, subject)
        self._run_transaction(
            lambda conn: self._write_entity_tx(conn, "rate_limit", entity_id, row),
        )

    def get_ephemeral_marker(
        self, *, namespace: str, subject: str, now: dt.datetime | None = None,
    ) -> str | None:
        row = self._read_entity("rate_limit", marker_entity_id(namespace, subject), dict)
        return marker_value(row, now or utcnow())

    def get_pool_book_mark(self, book_id: str) -> int | None:
        validated_id = check_pool_book_id(book_id)
        row = self._read_entity(POOL_BOOK_MARK_KIND, validated_id, dict)
        if row is None:
            return None
        return parse_pool_book_mark(row)

    def put_pool_book_mark(self, book_id: str, mark: int) -> None:
        validated_id = check_pool_book_id(book_id)
        body = pool_book_mark_body(mark)
        self._run_transaction(
            lambda conn: self._write_entity_tx(conn, POOL_BOOK_MARK_KIND, validated_id, body),
        )

    def get_pool_rounds_paused(self) -> bool:
        row = self._read_entity(POOL_ROUNDS_PAUSE_KIND, POOL_ROUNDS_PAUSE_ID, dict)
        if row is None:
            return False
        return parse_pool_rounds_pause(row)

    def put_pool_rounds_paused(self, paused: bool) -> None:
        body = pool_rounds_pause_body(paused)
        self._run_transaction(
            lambda conn: self._write_entity_tx(
                conn, POOL_ROUNDS_PAUSE_KIND, POOL_ROUNDS_PAUSE_ID, body
            ),
        )


def _dataclass_from_json(raw: Any, cls: type[T]) -> T:
    data = json.loads(raw) if isinstance(raw, str) else dict(raw)
    known = {field.name for field in dataclasses.fields(cast(Any, cls))}
    return cls(**{key: value for key, value in data.items() if key in known})


def _parse_timestamp(value: str) -> dt.datetime:
    parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.UTC)
    return parsed.astimezone(dt.UTC)


def _timestamp_string(value: dt.datetime | str) -> str:
    parsed = _parse_timestamp(value) if isinstance(value, str) else _as_utc(value)
    return parsed.astimezone(dt.UTC).isoformat().replace("+00:00", "Z")


def _rollup_retention_cutoff(now: dt.datetime) -> dt.datetime:
    current = now.astimezone(dt.UTC)
    cutoff_month = current.year * 12 + current.month - 1 - ROLLUP_RETENTION_MONTHS + 1
    year, zero_based_month = divmod(cutoff_month, 12)
    return dt.datetime(year, zero_based_month + 1, 1, tzinfo=dt.UTC)


def _as_utc(value: dt.datetime) -> dt.datetime:
    """Normalize a DB timestamp for comparison against a tz-aware floor.

    psycopg returns TIMESTAMPTZ as tz-aware, but a column written before the
    type was settled (or a backend returning naive values) would raise
    "can't compare offset-naive and offset-aware datetimes" mid-reserve —
    turning a limit check into a 500. Assume UTC for naive values, which is
    what every writer here stores.
    """
    return value if value.tzinfo is not None else value.replace(tzinfo=dt.UTC)


def _reservation_idempotency_id(workspace_id: str, key_hash: str, idempotency_key: str) -> str:
    """Scoped like authorization idempotency; bare keys can belong to other callers."""
    # JSON preserves field boundaries even when a key contains separators or NULs.
    digest = hashlib.sha256(
        json.dumps((workspace_id, key_hash, idempotency_key), separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return f"residem_{digest}"


def _gateway_idempotency_id(workspace_id: str, key_hash: str, idempotency_key: str) -> str:
    """Stable id for the gateway idempotency index entity.

    Hashed rather than concatenated so an idempotency key containing the
    separator cannot collide with a different (workspace, key) pair — the
    consequence of a collision is one customer's authorization being handed
    to another, so this is not a stylistic choice.
    """
    digest = hashlib.sha256(
        b"\x00".join(x.encode("utf-8") for x in (workspace_id, key_hash, idempotency_key))
    ).hexdigest()
    return f"gwidem_{digest}"
