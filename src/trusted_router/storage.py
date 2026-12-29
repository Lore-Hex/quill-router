from __future__ import annotations

import copy
import dataclasses
import datetime as dt
import hmac
import threading
import uuid
from collections.abc import Callable
from typing import Any, Literal, cast

from trusted_router import credit_transfer, phone_verification, pool_budget
from trusted_router.analytics_sink import AnalyticsSink, NullAnalyticsSink
from trusted_router.creator_identity import local_creator_username, validate_creator_username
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
from trusted_router.design_billing import MODEL as DESIGN_MODEL
from trusted_router.design_jobs import DesignJobs
from trusted_router.gateway_boot import GatewayBoot
from trusted_router.money import (
    DEFAULT_SIGNUP_CREDIT_MICRODOLLARS,
    check_auto_refill_settings,
    require_remembered_refusal_id,
)
from trusted_router.operational_analytics_freshness import (
    BACKEND_MEMORY,
    REASON_NOT_CONFIGURED,
    OutboxFreshness,
)
from trusted_router.receipt_keys import (
    ReceiptKeyWriteOutcome,
    merge_receipt_key_observation,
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
    ROUTABLE_PAID_STATUSES,
    ROUTABLE_PENDING_STATUSES,
    validate_routable_release_status,
)
from trusted_router.spend_windows import KeyLimitReserveResult
from trusted_router.storage_attribution import InMemoryAcquisitionAttribution
from trusted_router.storage_auth_context import build_session_auth_context
from trusted_router.storage_auth_sessions import InMemoryAuthSessions
from trusted_router.storage_broadcast import InMemoryBroadcastDestinations
from trusted_router.storage_byok import InMemoryByok
from trusted_router.storage_custom_models import InMemoryCustomModels
from trusted_router.storage_design_jobs import memory_design_jobs
from trusted_router.storage_email_blocks import InMemoryEmailBlocks
from trusted_router.storage_errors import StoreConflict
from trusted_router.storage_gcp_codec import (
    email_domain,
    starter_session_holder,
    starter_session_needs_write,
)
from trusted_router.storage_generations import InMemoryGenerations
from trusted_router.storage_group_buy import InMemoryBedrockGroupBuy
from trusted_router.storage_key_usage import freeze_chat_browser_keys
from trusted_router.storage_keys import InMemoryApiKeys
from trusted_router.storage_legacy_trust import trust_program_armed
from trusted_router.storage_models import (
    EMAIL_ATTACH_ALREADY_VERIFIED,
    EMAIL_ATTACH_ATTACHED,
    EMAIL_ATTACH_MISSING_USER,
    EMAIL_ATTACH_TAKEN,
    MANAGER_ROLES,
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
    CreditMoney,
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
    _is_expired,
    apply_topup_failure_email_claim,
    apply_topup_failure_email_release,
    apply_topup_failure_notice,
    apply_topup_session_expired,
    can_claim_topup_failure_notice,
    federated_api_key_from_record,
    federated_workspace_from_record,
    format_topup_failure_timestamp,
    iso_now,
    merge_gateway_boot,
    normalize_provider_access_role,
    normalize_provider_access_slug,
    owner_workspace_record,
    refreshed_shadow,
    topup_failure_recipient_eligible,
)
from trusted_router.storage_oauth_apps import InMemoryOAuthApps
from trusted_router.storage_oauth_codes import InMemoryOAuthCodes
from trusted_router.storage_pool_book_marks import (
    POOL_ROUNDS_PAUSE_ID,
    check_pool_book_id,
    parse_pool_book_mark,
    parse_pool_rounds_pause,
    pool_book_mark_body,
    pool_rounds_pause_body,
)
from trusted_router.storage_rate_limits import InMemoryRateLimits
from trusted_router.storage_synthetic import InMemorySyntheticChecks
from trusted_router.storage_user_access import USER_ACCESS_EVENT, apply_user_block
from trusted_router.storage_user_models import InMemoryUserProvidedModels
from trusted_router.storage_verification_tokens import InMemoryVerificationTokens
from trusted_router.storage_video_jobs import InMemoryVideoJobs
from trusted_router.storage_wallet_challenges import InMemoryWalletChallenges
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
    adverse_event_from_payload,
    adverse_event_latches,
    adverse_event_payload,
    adverse_restamp_wins,
    adverse_transition_outcome,
    compute_trust_tier,
    mark_waiting_payload,
    payment_or_grant_event,
    payment_recovery_target,
    validate_adverse_event,
)
from trusted_router.types import IdentityVerificationStatus, UsageType


def _new_trust_shard() -> dict[str, Any]:
    """The trust columns of one credit row, as a new row has them."""

    return {
        "trust_tier": 0,
        "trust_computed_at": None,
        "trust_latched_at": None,
        "trust_override_tier": None,
        "billing_pause_causes": [],
        "pause_epoch": 0,
        "trust_reconciled_through": None,
    }


class InMemoryStore:
    """Local/test implementation of the Spanner + ClickHouse store boundary.

    The methods mirror the production responsibilities:
    - Spanner-like strongly consistent transactional state for accounts/credits.
    - ClickHouse-like append/query analytics for generation usage.
    """

    def __init__(
        self,
        *,
        trust_settings: Any = None,
        max_workspaces_per_owner: int = 25,
        trust_qualifying_providers: frozenset[str] = frozenset({"stripe", "x402"}),
        trust_tier3_min_days: int = 30,
        trust_tier3_min_paid_microdollars: int = 50_000_000,
    ) -> None:
        self._lock = threading.RLock()
        self.trust_settings = trust_settings
        self.max_workspaces_per_owner = int(max_workspaces_per_owner)
        self.trust_qualifying_providers = trust_qualifying_providers
        self.trust_tier3_min_days = int(trust_tier3_min_days)
        self.trust_tier3_min_paid_microdollars = int(
            trust_tier3_min_paid_microdollars
        )
        self.social_reward_enrollments: dict[str, SocialRewardEnrollment] = {}
        self.users: dict[str, User] = {}
        self.user_access_events: dict[str, dict[str, Any]] = {}
        self._company_affiliation_documents: dict[str, dict[str, Any]] = {}
        self._company_affiliation_directory: Any = None
        self.user_ids_by_email: dict[str, str] = {}
        self.user_ids_by_wallet: dict[str, str] = {}
        self.user_ids_by_username: dict[str, str] = {}
        self.provider_access_grants: dict[tuple[str, str], ProviderAccessGrant] = {}
        self.workspaces: dict[str, Workspace] = {}
        self.members: dict[tuple[str, str], Member] = {}
        self.credits: dict[str, CreditAccount] = {}
        self.credit_money: dict[str, CreditMoney] = {}
        self.topup_failure_notices: dict[str, TopupFailureNotice] = {}
        self.topup_failure_email_users: dict[str, TopupFailureEmailUser] = {}
        self.refill_claims: dict[str, RefillClaim] = {}
        self.refill_trigger_keys: set[str] = set()
        self.stripe_events: set[str] = set()
        self.refused_debit_events: set[str] = set()
        self._pool_holds: dict[str, dict[str, Any]] = {}
        self.trust_events: dict[tuple[str, str], TrustEvent] = {}
        self.trust_inbox: dict[tuple[str, str], TrustInboxRow] = {}
        self.trust_inbox_resolutions: dict[str, dict[str, Any]] = {}
        self.trust_paypal_refunds: dict[str, str] = {}
        self.owner_workspaces: set[tuple[str, str]] = set()
        self.trust_overrides: dict[str, TrustOverride] = {}
        self.trust_abuse_audits: dict[tuple[str, str], dict[str, Any]] = {}
        self.trust_demotion_remainders: set[tuple[str, str]] = set()
        self.trust_backfills: dict[tuple[str, str, str, str, str], dict[str, Any]] = {}
        self.credit_trust_shards: dict[tuple[str, int], dict[str, Any]] = {}
        self._reservation_pause_epochs: dict[str, int] = {}
        self._paused_authorizations: set[tuple[str, str, str]] = set()
        self.abuse_pause_clears: set[tuple[str, str]] = set()
        self.resale_entities: dict[tuple[str, str], dict[str, Any]] = {}
        self.reserved_notifications: dict[str, dict[str, Any]] = {}
        self.webhook_events: set[tuple[str, str]] = set()
        self.managed_key_promotions: set[tuple[str, str]] = set()
        self.retirement_notices: dict[str, dict[str, str]] = {}
        self.earnings_money: dict[str, tuple[int, int]] = {}
        self.user_transfer_daily: dict[tuple[str, str], int] = {}
        #: Starter-credit grants per email domain (see signup_gate).
        self.signup_credit_domains: dict[str, int] = {}
        #: Client sessions claimed by never-funded workspaces (starter_session_gate).
        self.starter_sessions: dict[str, dict[str, Any]] = {}
        self.credit_movements: dict[tuple[str, str], CreditMovement] = {}
        self.routable_payout_profiles: dict[str, RoutablePayoutProfile] = {}
        self.routable_payout_profile_users_by_company: dict[str, str] = {}
        self.earnings_cashouts: dict[tuple[str, str], EarningsCashout] = {}
        self.earnings_cashout_idempotency: dict[str, tuple[str, str, str]] = {}
        self.earnings_cashouts_by_routable_payable: dict[str, tuple[str, str]] = {}
        self.earnings_cashouts_by_external_id: dict[str, tuple[str, str]] = {}
        self.lifetime_topups: dict[str, int] = {}
        # Cross-plane credit transfer (trusted_router.credit_transfer).
        # `credit_transfers` is this plane as the SOURCE (escrow records);
        # `credit_transfer_claims` is this plane as the DESTINATION (the
        # insert-once verdict per transfer id). One store can be both.
        self.credit_transfers: dict[str, CreditTransfer] = {}
        self.credit_transfer_claims: dict[str, dict[str, Any]] = {}
        self.client_events_batches: list[dict[str, Any]] = []
        self.client_event_ids: set[str] = set()
        self.receipt_keys: dict[str, ReceiptKey] = {}
        self.gateway_boots: dict[str, GatewayBoot] = {}
        self.pool_book_marks: dict[str, Any] = {}
        self.pool_rounds_pause: dict[str, Any] = {}
        #: Federated settlement claims, keyed (source_plane, authorization_id).
        #: Insert-once: the recorded terms are the verdict for every replay.
        self.federated_settlement_claims: dict[tuple[str, str], dict[str, Any]] = {}
        #: Aggregate clamp counters, keyed (source_plane, workspace_id, utc_date).
        self.federated_settlement_windows: dict[tuple[str, str, str], int] = {}
        # Composed feature stores. Each owns its own state and is importable
        # on its own. Keeps storage.py focused on identity + credit ledger;
        # spend control / BYOK / OAuth codes / auth sessions / generations /
        # rate limits / wallet / SES all live in their own modules.
        self.api_keys = InMemoryApiKeys(
            credits_by_workspace=self.credits,
            credit_money_by_workspace=self.credit_money,
            lock=self._lock,
        )
        self.acquisition_store = InMemoryAcquisitionAttribution(lock=self._lock)
        self.bedrock_group_buy_store = InMemoryBedrockGroupBuy(lock=self._lock)
        self.generation_store = InMemoryGenerations(
            lock=self._lock,
            add_usage_to_key=self.api_keys.add_usage,
        )
        self.synthetic_store = InMemorySyntheticChecks(lock=self._lock)
        self.byok_store = InMemoryByok(lock=self._lock)
        self.custom_model_store = InMemoryCustomModels(lock=self._lock)
        self.user_model_store = InMemoryUserProvidedModels(lock=self._lock)
        self.broadcast_store = InMemoryBroadcastDestinations(lock=self._lock)
        self.video_job_store = InMemoryVideoJobs(lock=self._lock)
        self.design_jobs = memory_design_jobs()
        self.auth_session_store = InMemoryAuthSessions(lock=self._lock)
        self.oauth_code_store = InMemoryOAuthCodes(lock=self._lock)
        self.oauth_app_store = InMemoryOAuthApps(lock=self._lock)
        self.consent_requests: dict[str, ConsentRequest] = {}
        self.rate_limit_store = InMemoryRateLimits(lock=self._lock)
        self.wallet_challenges = InMemoryWalletChallenges()
        self.verification_tokens = InMemoryVerificationTokens()
        self.email_blocks = InMemoryEmailBlocks()

    def reset(self) -> None:
        with self._lock:
            self._company_affiliation_documents.clear()
            self._company_affiliation_directory = None
            self.social_reward_enrollments.clear()
            self.users.clear()
            self.user_ids_by_email.clear()
            self.user_ids_by_wallet.clear()
            self.user_ids_by_username.clear()
            self.provider_access_grants.clear()
            self.workspaces.clear()
            self.members.clear()
            self.credits.clear()
            self.credit_money.clear()
            self.topup_failure_notices.clear()
            self.topup_failure_email_users.clear()
            self.stripe_events.clear()
            self.refused_debit_events.clear()
            self._pool_holds.clear()
            self.trust_events.clear()
            self.trust_inbox.clear()
            self.owner_workspaces.clear()
            self.trust_overrides.clear()
            self.trust_abuse_audits.clear()
            self.user_access_events.clear()
            self.trust_demotion_remainders.clear()
            self.trust_backfills.clear()
            self.credit_trust_shards.clear()
            self._reservation_pause_epochs.clear()
            self._paused_authorizations.clear()
            self.abuse_pause_clears.clear()
            self.reserved_notifications.clear()
            self.resale_entities.clear()
            self.webhook_events.clear()
            self.managed_key_promotions.clear()
            self.retirement_notices.clear()
            self.earnings_money.clear()
            self.credit_movements.clear()
            self.user_transfer_daily.clear()
            self.signup_credit_domains.clear()
            self.starter_sessions.clear()
            self.routable_payout_profiles.clear()
            self.routable_payout_profile_users_by_company.clear()
            self.earnings_cashouts.clear()
            self.earnings_cashout_idempotency.clear()
            self.earnings_cashouts_by_routable_payable.clear()
            self.earnings_cashouts_by_external_id.clear()
            self.lifetime_topups.clear()
            self.credit_transfers.clear()
            self.credit_transfer_claims.clear()
            self.client_events_batches.clear()
            self.client_event_ids.clear()
            self.receipt_keys.clear()
            self.gateway_boots.clear()
            self.pool_book_marks.clear()
            self.pool_rounds_pause.clear()
            self.api_keys.reset()
            self.acquisition_store.reset()
            self.bedrock_group_buy_store.reset()
            self.generation_store.reset()
            self.synthetic_store.reset()
            self.byok_store.reset()
            self.custom_model_store.reset()
            self.user_model_store.reset()
            self.broadcast_store.reset()
            self.video_job_store.reset()
            self.design_jobs = memory_design_jobs()
            self.auth_session_store.reset()
            self.oauth_code_store.reset()
            self.oauth_app_store.reset()
            self.consent_requests.clear()
            self.rate_limit_store.reset()
            self.wallet_challenges.reset()
            self.verification_tokens.reset()
            self.email_blocks.reset()

    def readiness_check(self) -> None:
        """The in-memory backend has no external serving dependency."""

    def observe_receipt_key(
        self,
        record: ReceiptKey,
        *,
        refresh_last_seen: bool = True,
    ) -> ReceiptKeyWriteOutcome:
        with self._lock:
            same_kid = [row for row in self.receipt_keys.values() if row.kid == record.kid]
            if same_kid and receipt_key_kid_collides(same_kid[0], record):
                return "conflict"
            validated, outcome = merge_receipt_key_observation(None, record)
            if validated is None or outcome != "appended":
                return outcome
            legacy = self.receipt_keys.pop(record.kid, None)
            if legacy is not None:
                legacy = with_receipt_attestation_sha256(legacy)
                legacy_id = receipt_key_entity_id(legacy.kid, legacy.att_sha256)
                self.receipt_keys[legacy_id] = legacy
            entity_id = receipt_key_entity_id(validated.kid, validated.att_sha256)
            merged, outcome = merge_receipt_key_observation(
                self.receipt_keys.get(entity_id),
                validated,
                refresh_last_seen=refresh_last_seen,
            )
            if merged is not None and outcome in {"appended", "refreshed"}:
                self.receipt_keys[entity_id] = merged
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
        with self._lock:
            if phase == "v":
                rows = [
                    with_receipt_attestation_sha256(row)
                    for entity_id, row in self.receipt_keys.items()
                    if entity_id != row.kid
                ]
                if after is not None:
                    rows = [row for row in rows if (row.kid, row.att_sha256) > after]
                rows.sort(key=lambda row: (row.kid, row.att_sha256))
                return rows[:bounded]
            if phase == "l":
                legacy_rows = [
                    (entity_id, with_receipt_attestation_sha256(row))
                    for entity_id, row in self.receipt_keys.items()
                    if entity_id == row.kid
                    and (legacy_after is None or entity_id > legacy_after)
                ]
                legacy_rows.sort(key=lambda item: item[0])
                return [row for _, row in legacy_rows[:bounded]]
            if phase is not None:
                raise ValueError(f"unknown receipt-key pagination phase: {phase!r}")
            backfilled: dict[str, ReceiptKey] = {}
            for row in self.receipt_keys.values():
                row = with_receipt_attestation_sha256(row)
                entity_id = receipt_key_entity_id(row.kid, row.att_sha256)
                existing = backfilled.get(entity_id)
                if existing is not None:
                    merged, _ = merge_receipt_key_observation(existing, row)
                    if merged is not None:
                        row = merged
                backfilled[entity_id] = row
            self.receipt_keys = backfilled
            rows = [row for row in backfilled.values() if kid is None or row.kid == kid]
            if after is not None:
                rows = [row for row in rows if (row.kid, row.att_sha256) > after]
            rows.sort(key=lambda row: (row.kid, row.att_sha256))
            return rows[:bounded]

    def observe_gateway_boot(self, record: GatewayBoot) -> GatewayBoot:
        with self._lock:
            existing = self.gateway_boots.get(record.kid)
            merged = merge_gateway_boot(existing, record)
            self.gateway_boots[record.kid] = merged
            return merged

    def get_gateway_boot(self, kid: str) -> GatewayBoot | None:
        with self._lock:
            return self.gateway_boots.get(kid)

    def get_social_reward_enrollment(self, user_id: str) -> SocialRewardEnrollment | None:
        with self._lock:
            record = self.social_reward_enrollments.get(user_id)
            return dataclasses.replace(record) if record is not None else None

    def dismiss_social_rewards(self, user_id: str) -> bool:
        with self._lock:
            record = self.social_reward_enrollments.get(user_id)
            if record is None or record.dismissed:
                return False
            record.dismissed = True
            return True

    def mark_social_reward_first_call(self, user_id: str) -> bool:
        with self._lock:
            record = self.social_reward_enrollments.get(user_id)
            if record is None or record.first_call_complete:
                return False
            record.first_call_complete = True
            return True

    def has_credit_grant(self, workspace_id: str, event_id: str) -> bool:
        with self._lock:
            event = self.trust_events.get((workspace_id, event_id))
            return event is not None and event.kind == "grant"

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
        with self._lock:
            normalized_email = _normalize_email(email or user_id)
            existing_id = self.user_ids_by_email.get(normalized_email)
            if existing_id is not None:
                return self.users[existing_id]

            if credit_domain_limit is not None and trial_credit_microdollars:
                domain = email_domain(normalized_email)
                granted = self.signup_credit_domains.get(domain, 0)
                if granted >= credit_domain_limit:
                    trial_credit_microdollars = 0
                    social_rewards_issuer = None
                else:
                    self.signup_credit_domains[domain] = granted + 1
            new_id = str(uuid.uuid4())
            self.users[new_id] = User(
                id=new_id, email=normalized_email, email_verified=email_verified
            )
            self.user_ids_by_email[normalized_email] = new_id
            workspace = self.create_workspace(
                owner_user_id=new_id,
                name="Personal Workspace",
                trial_credit_microdollars=trial_credit_microdollars,
            )
            if social_rewards_issuer is not None:
                self.social_reward_enrollments[new_id] = SocialRewardEnrollment(
                    new_id, workspace.id, social_rewards_issuer
                )
            return self.users[new_id]

    def grant_provider_access(
        self,
        user_id: str,
        provider: str,
        *,
        role: str = "viewer",
    ) -> ProviderAccessGrant:
        normalized_provider = normalize_provider_access_slug(provider)
        normalized_role = normalize_provider_access_role(role)
        if user_id not in self.users:
            raise ValueError("user does not exist")
        grant = ProviderAccessGrant(
            user_id=user_id,
            provider=normalized_provider,
            role=normalized_role,
        )
        with self._lock:
            self.provider_access_grants[(user_id, normalized_provider)] = grant
        return grant

    def list_provider_access_for_user(self, user_id: str) -> list[ProviderAccessGrant]:
        with self._lock:
            return sorted(
                (
                    grant
                    for (grant_user_id, _), grant in self.provider_access_grants.items()
                    if grant_user_id == user_id
                ),
                key=lambda grant: grant.provider,
            )

    def list_provider_access_for_provider(self, provider: str) -> list[ProviderAccessGrant]:
        normalized_provider = normalize_provider_access_slug(provider)
        with self._lock:
            return sorted(
                (
                    grant
                    for grant in self.provider_access_grants.values()
                    if grant.provider == normalized_provider
                ),
                key=lambda grant: grant.user_id,
            )

    def revoke_provider_access(self, user_id: str, provider: str) -> bool:
        normalized_provider = normalize_provider_access_slug(provider)
        with self._lock:
            return self.provider_access_grants.pop((user_id, normalized_provider), None) is not None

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
        """Atomically create a new account end-to-end. Returns None if the
        email is already registered."""
        with self._lock:
            if self.user_ids_by_email.get(_normalize_email(email)) is not None:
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
                workspace.name = workspace_name
            raw_key, api_key = self.create_api_key(
                workspace_id=workspace.id,
                name="Signup key",
                creator_user_id=user.id,
                management=True,
            )
            trial = self.credit_money[workspace.id].total_credits_microdollars
        return SignupResult(
            user=user,
            workspace=workspace,
            raw_key=raw_key,
            api_key=api_key,
            trial_credit_microdollars=trial,
        )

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

    # Auth sessions delegate to storage_auth_sessions.InMemoryAuthSessions.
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
        """Resolve a session principal under one lock.

        Production backends implement the same contract with one strong SQL
        statement.  Keeping the in-memory implementation atomic makes tests
        model the same point-in-time membership decision instead of a sequence
        of independently locked lookups.
        """
        with self._lock:
            session = self.auth_session_store.get_by_raw(raw_token)
            if session is None:
                return None
            user = self.users.get(session.user_id)
            memberships: list[tuple[Member, Workspace]] = []
            for (workspace_id, user_id), candidate_member in self.members.items():
                if user_id != session.user_id:
                    continue
                candidate = self.workspaces.get(workspace_id)
                if candidate is None:
                    continue
                memberships.append((candidate_member, candidate))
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
        with self._lock:
            owner = self.users.get(owner_user_id)
            if owner is not None and owner.disabled:
                raise ValueError("account_closed")
            owned = sorted(
                workspace_id
                for owner_id, workspace_id in self.owner_workspaces
                if owner_id == owner_user_id
            )
            if len(owned) >= self.max_workspaces_per_owner:
                raise WorkspaceOwnerLimitExceeded(
                    "owner has reached TR_MAX_WORKSPACES_PER_OWNER"
                )
            require_owner_trust_budget(
                [self.credits[workspace_id].shard_count for workspace_id in owned]
                + [1]
            )
            workspace = Workspace(id=str(uuid.uuid4()), name=name, owner_user_id=owner_user_id)
            self.workspaces[workspace.id] = workspace
            self.members[(workspace.id, owner_user_id)] = Member(
                workspace_id=workspace.id, user_id=owner_user_id, role="owner"
            )
            # Account creation passes the configured starter amount explicitly.
            # Secondary workspaces omit it and therefore start at zero.
            initial_total = 0 if trial_credit_microdollars is None else trial_credit_microdollars
            self.credits[workspace.id] = CreditAccount(workspace_id=workspace.id)
            self.credit_money[workspace.id] = CreditMoney(total_credits_microdollars=initial_total)
            self.owner_workspaces.add((owner_user_id, workspace.id))
            owner = self.users.get(owner_user_id)
            if owner is not None:
                owner.owner_workspace_count = len(owned) + 1
            self.credit_trust_shards[(workspace.id, 0)] = _new_trust_shard()
            if initial_total > 0:
                recorded_at = dt.datetime.now(dt.UTC)
                event_id = f"provisioning:{workspace.id}"
                self.trust_events[(workspace.id, event_id)] = payment_or_grant_event(
                    workspace.id,
                    event_id,
                    initial_total,
                    CreditProvenance("provisioning", "system", None, recorded_at),
                    recorded_at=recorded_at,
                )
            return workspace

    def list_workspaces_for_user(self, user_id: str) -> list[Workspace]:
        with self._lock:
            ids = [
                wid for (wid, uid), member in self.members.items() if uid == user_id and member.role
            ]
            return [self.workspaces[wid] for wid in ids if not self.workspaces[wid].deleted]

    def get_workspace(self, workspace_id: str) -> Workspace | None:
        with self._lock:
            workspace = self.workspaces.get(workspace_id)
            if workspace is None or workspace.deleted:
                return None
            return workspace

    def get_workspace_for_owner_check(self, workspace_id: str) -> Workspace | None:
        with self._lock:
            return owner_workspace_record(self.workspaces.get(workspace_id))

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
        with self._lock:
            workspace = self.workspaces.get(workspace_id)
            if workspace is None:
                return None
            if name is not None:
                workspace.name = name
            if origin_policy is not None:
                workspace.origin_policy = origin_policy
            if deleted is not None:
                inventory_key = (workspace.owner_user_id, workspace.id)
                if workspace.deleted and not deleted:
                    owned = [
                        wid
                        for owner_id, wid in self.owner_workspaces
                        if owner_id == workspace.owner_user_id
                    ]
                    if len(owned) >= self.max_workspaces_per_owner:
                        raise WorkspaceOwnerLimitExceeded(
                            "owner has reached TR_MAX_WORKSPACES_PER_OWNER"
                        )
                    require_owner_trust_budget(
                        [self.credits[wid].shard_count for wid in owned]
                        + [self.credits[workspace.id].shard_count]
                    )
                    self.owner_workspaces.add(inventory_key)
                    owner = self.users.get(workspace.owner_user_id)
                    if owner is not None:
                        owner.owner_workspace_count = len(owned) + 1
                elif not workspace.deleted and deleted:
                    self.owner_workspaces.discard(inventory_key)
                    owner = self.users.get(workspace.owner_user_id)
                    if owner is not None:
                        owner.owner_workspace_count = max(0, owner.owner_workspace_count - 1)
                    now = dt.datetime.now(dt.UTC)
                    for (candidate_workspace_id, _), row in self.credit_trust_shards.items():
                        if candidate_workspace_id == workspace.id:
                            row["trust_tier"] = 0
                            row["trust_latched_at"] = row["trust_latched_at"] or now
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
            return workspace

    def transfer_workspace_ownership(
        self, workspace_id: str, new_owner_user_id: str
    ) -> Workspace:
        with self._lock:
            workspace = self.workspaces.get(workspace_id)
            if workspace is None or workspace.deleted:
                raise ValueError("workspace_not_found")
            if new_owner_user_id == workspace.owner_user_id:
                return workspace
            owned = [
                wid
                for owner_id, wid in self.owner_workspaces
                if owner_id == new_owner_user_id
            ]
            if len(owned) >= self.max_workspaces_per_owner:
                raise WorkspaceOwnerLimitExceeded(
                    "owner has reached TR_MAX_WORKSPACES_PER_OWNER"
                )
            require_owner_trust_budget(
                [self.credits[wid].shard_count for wid in owned]
                + [self.credits[workspace_id].shard_count]
            )
            old_owner_id = workspace.owner_user_id
            self.owner_workspaces.discard((old_owner_id, workspace_id))
            self.owner_workspaces.add((new_owner_user_id, workspace_id))
            old_member = self.members.pop((workspace_id, old_owner_id), None)
            if old_member is not None:
                self.members[(workspace_id, old_owner_id)] = Member(
                    workspace_id=workspace_id,
                    user_id=old_owner_id,
                    role="admin",
                    created_at=old_member.created_at,
                )
            self.members[(workspace_id, new_owner_user_id)] = Member(
                workspace_id=workspace_id,
                user_id=new_owner_user_id,
                role="owner",
            )
            workspace.owner_user_id = new_owner_user_id
            old_owner = self.users.get(old_owner_id)
            if old_owner is not None:
                old_owner.owner_workspace_count = max(0, old_owner.owner_workspace_count - 1)
            new_owner = self.users.get(new_owner_user_id)
            if new_owner is not None:
                new_owner.owner_workspace_count = len(owned) + 1
            return workspace

    def set_workspace_trust_override(
        self,
        workspace_id: str,
        *,
        tier: int,
        identity_bypass: bool,
        operator_identity: str,
        reason: str,
    ) -> TrustOverride:
        if not 0 <= int(tier) <= 3:
            raise ValueError("trust override tier must be between 0 and 3")
        if not operator_identity.strip() or not reason.strip():
            raise ValueError("operator identity and reason are required")
        with self._lock:
            workspace = self.workspaces.get(workspace_id)
            account = self.credits.get(workspace_id)
            if workspace is None or workspace.deleted or account is None:
                raise ValueError("workspace_not_found")
            now = dt.datetime.now(dt.UTC)
            record = TrustOverride(
                workspace_id=workspace_id,
                tier=int(tier),
                identity_bypass=bool(identity_bypass),
                operator_identity=operator_identity.strip(),
                reason=reason.strip(),
                set_at=now,
            )
            owner = self.users.get(workspace.owner_user_id)
            events = [
                event
                for (candidate_workspace_id, _), event in self.trust_events.items()
                if candidate_workspace_id == workspace_id
            ]
            for shard in range(account.shard_count):
                row = self.credit_trust_shards[(workspace_id, shard)]
                decision = compute_trust_tier(
                    events,
                    owner_identity_status=(owner.identity_status if owner else "none"),
                    trust_latched_at=row["trust_latched_at"],
                    trust_override_tier=tier,
                    qualifying_providers=self.trust_qualifying_providers,
                    tier3_min_days=self.trust_tier3_min_days,
                    tier3_min_paid_microdollars=self.trust_tier3_min_paid_microdollars,
                    now=now,
                    identity_bypass=identity_bypass,
                )
                row["trust_override_tier"] = int(tier)
                row["trust_tier"] = decision.effective_tier
                row["trust_computed_at"] = now
            self.trust_overrides[workspace_id] = record
            return record

    def record_workspace_abuse_and_demote(
        self,
        workspace_id: str,
        *,
        abuse_ref: str,
        operator_identity: str,
        reason: str,
    ) -> bool:
        if not abuse_ref.strip() or not operator_identity.strip() or not reason.strip():
            raise ValueError("abuse_ref, operator identity and reason are required")
        with self._lock:
            for event in self.trust_events.values():
                if event.provider == "operator" and event.adverse_ref == abuse_ref:
                    if event.workspace_id != workspace_id or event.kind != "abuse":
                        raise ValueError("abuse_ref_conflict")
                    return False
            workspace = self.workspaces.get(workspace_id)
            account = self.credits.get(workspace_id)
            if workspace is None or workspace.deleted or account is None:
                raise ValueError("workspace_not_found")
            now = dt.datetime.now(dt.UTC)
            event_id = f"abuse:{abuse_ref}"
            self.trust_events[(workspace_id, event_id)] = TrustEvent(
                workspace_id=workspace_id,
                event_id=event_id,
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
            self.trust_abuse_audits[(workspace_id, abuse_ref)] = {
                "workspace_id": workspace_id,
                "abuse_ref": abuse_ref,
                "operator_identity": operator_identity.strip(),
                "reason": reason.strip(),
                "recorded_at": now.isoformat(),
            }
            workspace.billing_pause_causes = sorted(
                {*workspace.billing_pause_causes, "abuse"}
            )
            workspace.billing_paused = True
            workspace.billing_pause_reason = reason.strip()
            for shard in range(account.shard_count):
                row = self.credit_trust_shards[(workspace_id, shard)]
                causes = sorted({*row["billing_pause_causes"], "abuse"})
                row.update(
                    trust_tier=0,
                    trust_latched_at=row["trust_latched_at"] or now,
                    billing_pause_causes=causes,
                    pause_epoch=int(row["pause_epoch"] or 0) + 1,
                )
            return True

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
        with self._lock:
            audit_key = (workspace_id, abuse_ref)
            if audit_key in self.abuse_pause_clears:
                return False
            workspace = self.workspaces.get(workspace_id)
            account = self.credits.get(workspace_id)
            if workspace is None or workspace.deleted or account is None:
                raise ValueError("workspace_not_found")
            self.abuse_pause_clears.add(audit_key)
            workspace.billing_pause_causes = sorted(
                set(workspace.billing_pause_causes) - {"abuse"}
            )
            workspace.billing_paused = bool(workspace.billing_pause_causes)
            workspace.billing_pause_reason = reason.strip()
            for shard in range(account.shard_count):
                row = self.credit_trust_shards[(workspace_id, shard)]
                causes = sorted(set(row["billing_pause_causes"]) - {"abuse"})
                if causes != row["billing_pause_causes"]:
                    row["pause_epoch"] = int(row["pause_epoch"] or 0) + 1
                row["billing_pause_causes"] = causes
            return True

    def backfill_owner_inventory(self, *, source_version: str, environment: str) -> int:
        source_version = source_version.strip()
        environment = environment.strip()
        if not source_version or not environment:
            raise ValueError("source_version and environment are required")
        with self._lock:
            expected = {
                (workspace.owner_user_id, workspace.id)
                for workspace in self.workspaces.values()
                if not workspace.deleted and not workspace.federated_home
            }
            changed = len(self.owner_workspaces ^ expected)
            self.owner_workspaces = expected
            for user in self.users.values():
                user.owner_workspace_count = sum(
                    owner_id == user.id for owner_id, _ in expected
                )
            now = dt.datetime.now(dt.UTC)
            self.trust_backfills[(
                OWNER_INVENTORY_PROVIDER,
                OWNER_INVENTORY_ACCOUNT_ID,
                environment,
                OWNER_INVENTORY_SOURCE,
                source_version,
            )] = {
                "provider": OWNER_INVENTORY_PROVIDER,
                "account_id": OWNER_INVENTORY_ACCOUNT_ID,
                "environment": environment,
                "source": OWNER_INVENTORY_SOURCE,
                "source_version": source_version,
                "history_start": now,
                "closed_through": now,
                "consistency_delay_seconds": 0,
                "unmatched_count": 0,
                "semantic_mismatch_count": 0,
                "completed_at": now,
            }
            return changed

    def get_credit_account(self, workspace_id: str) -> CreditAccount | None:
        with self._lock:
            return self.credits.get(workspace_id)

    def credit_money_snapshot(self, workspace_id: str) -> tuple[int, int, int] | None:
        money = self.credit_money.get(workspace_id)
        if money is None:
            return None
        return (
            money.total_credits_microdollars,
            money.total_usage_microdollars,
            money.reserved_microdollars,
        )

    def add_members(
        self, workspace_id: str, emails: list[str], role: str = "member"
    ) -> list[Member]:
        with self._lock:
            users = [self.ensure_user(email) for email in emails]
            resolved: dict[str, Member] = {}
            for user_id in dict.fromkeys(user.id for user in users):
                existing = self.members.get((workspace_id, user_id))
                if existing is not None and existing.role in MANAGER_ROLES:
                    resolved[user_id] = existing  # an add never rewrites a manager (MANAGER_ROLES)
                    continue
                member = Member(workspace_id=workspace_id, user_id=user_id, role=role)
                self.members[(workspace_id, user_id)] = member
                resolved[user_id] = member
            return [resolved[user.id] for user in users]

    def remove_members(self, workspace_id: str, user_ids: list[str]) -> None:
        removed: list[str] = []
        with self._lock:
            for identifier in user_ids:
                user_id = self._resolve_user_identifier(identifier)
                if user_id is not None:
                    self.members.pop((workspace_id, user_id), None)
                    removed.append(user_id)
        # An id and an email naming one user freeze that user's keys once.
        for user_id in dict.fromkeys(removed):
            freeze_chat_browser_keys(self, workspace_id, user_id)

    def list_members(self, workspace_id: str) -> list[Member]:
        with self._lock:
            return [member for (wid, _), member in self.members.items() if wid == workspace_id]

    def user_can_manage(self, user_id: str, workspace_id: str) -> bool:
        with self._lock:
            member = self.members.get((workspace_id, user_id))
            return member is not None and member.role in {"owner", "admin"}

    def user_is_member(self, user_id: str, workspace_id: str) -> bool:
        with self._lock:
            return (workspace_id, user_id) in self.members

    def get_user(self, user_id: str) -> User | None:
        with self._lock:
            return self.users.get(user_id)

    def close_user_account(self, user_id: str) -> User | None:
        from trusted_router.storage_account_closure import close_memory
        return close_memory(self, user_id)

    def set_user_blocked(
        self, user_id: str, *, blocked: bool, operator_identity: str, reason: str
    ) -> bool:
        def write(kind: str, key: str, value: Any) -> None:
            if kind == USER_ACCESS_EVENT:
                self.user_access_events[key] = value
            else:
                self.users[key] = value

        with self._lock:
            return apply_user_block(
                self.users.get(user_id),
                blocked=blocked,
                operator_identity=operator_identity,
                reason=reason,
                write=write,
            )

    def find_user_by_email(self, email: str) -> User | None:
        with self._lock:
            user_id = self.user_ids_by_email.get(_normalize_email(email))
            if user_id is None:
                return None
            return self.users.get(user_id)

    def find_user_by_wallet(self, address: str) -> User | None:
        with self._lock:
            user_id = self.user_ids_by_wallet.get(address.strip().lower())
            if user_id is None:
                return None
            return self.users.get(user_id)

    def find_user_by_username(
        self, username: str, *, fallback_user_id: str = ""
    ) -> User | None:
        try:
            normalized = validate_creator_username(username)
        except ValueError:
            return None
        with self._lock:
            user_id = self.user_ids_by_username.get(normalized)
            # Always read a user row; transfers supply the real sender on a miss.
            user = self.users.get(user_id if user_id is not None else fallback_user_id)
            return user if user_id is not None else None

    def claim_user_username(self, user_id: str, username: str) -> User:
        normalized = validate_creator_username(username)
        with self._lock:
            user = self.users.get(user_id)
            if user is None:
                raise ValueError("user_not_found")
            if user.username:
                if user.username == normalized:
                    return user
                raise ValueError("creator_username_immutable")
            owner = self.user_ids_by_username.get(normalized)
            if owner is not None and owner != user_id:
                raise ValueError("creator_username_taken")
            user.username = normalized
            self.user_ids_by_username[normalized] = user_id
            return user

    def create_wallet_user(self, address: str) -> User:
        """Create a fresh user keyed only by wallet address. email and
        email_verified stay unset until the verification flow completes."""
        with self._lock:
            normalized = address.strip().lower()
            existing = self.user_ids_by_wallet.get(normalized)
            if existing is not None:
                return self.users[existing]
            new_id = str(uuid.uuid4())
            self.users[new_id] = User(id=new_id, email=None, wallet_address=normalized)
            self.user_ids_by_wallet[normalized] = new_id
            self.create_workspace(
                owner_user_id=new_id,
                name="Personal Workspace",
                trial_credit_microdollars=0,
            )
            return self.users[new_id]

    def set_user_email(self, user_id: str, email: str) -> User | None:
        """Attach an email to a wallet-only user. Returns None if email
        collides with another existing user. Does not verify it."""
        with self._lock:
            normalized_email = _normalize_email(email)
            existing = self.user_ids_by_email.get(normalized_email)
            if existing is not None and existing != user_id:
                return None
            user = self.users.get(user_id)
            if user is None:
                return None
            previous_email = _normalize_email(user.email) if user.email else None
            if user.email and _normalize_email(user.email) in self.user_ids_by_email:
                self.user_ids_by_email.pop(_normalize_email(user.email), None)
            user.email = normalized_email
            if previous_email != normalized_email:
                user.email_verified = False
            self.user_ids_by_email[normalized_email] = user_id
            return user

    def attach_verified_email(self, user_id: str, email: str) -> str:
        with self._lock:
            normalized_email = _normalize_email(email)
            owner = self.user_ids_by_email.get(normalized_email)
            if owner is not None and owner != user_id:
                return EMAIL_ATTACH_TAKEN
            user = self.users.get(user_id)
            if user is None:
                return EMAIL_ATTACH_MISSING_USER
            previous_email = _normalize_email(user.email) if user.email else None
            if user.email_verified and previous_email:
                if previous_email != normalized_email:
                    return EMAIL_ATTACH_ALREADY_VERIFIED
                return EMAIL_ATTACH_ATTACHED
            if previous_email and previous_email != normalized_email:
                if self.user_ids_by_email.get(previous_email) == user_id:
                    self.user_ids_by_email.pop(previous_email, None)
            user.email = normalized_email
            user.email_verified = True
            self.user_ids_by_email[normalized_email] = user_id
            return EMAIL_ATTACH_ATTACHED

    def mark_user_email_verified(self, user_id: str) -> User | None:
        with self._lock:
            user = self.users.get(user_id)
            if user is None:
                return None
            user.email_verified = True
            return user

    def _demote_owner_locked(self, owner_user_id: str, *, now: dt.datetime) -> None:
        workspace_ids = sorted(
            workspace_id
            for candidate_owner, workspace_id in self.owner_workspaces
            if candidate_owner == owner_user_id
        )
        shard_counts = [self.credits[workspace_id].shard_count for workspace_id in workspace_ids]
        mutations = sum(shard_counts) * TRUST_REPLICATED_COLUMN_COUNT
        remaining_budget = TRUST_OWNER_MUTATION_BUDGET
        for workspace_id, shard_count in zip(workspace_ids, shard_counts, strict=True):
            cost = shard_count * TRUST_REPLICATED_COLUMN_COUNT
            if mutations > TRUST_OWNER_MUTATION_BUDGET and cost > remaining_budget:
                self.trust_demotion_remainders.add((owner_user_id, workspace_id))
                continue
            remaining_budget -= cost
            override = self.trust_overrides.get(workspace_id)
            for shard in range(shard_count):
                row = self.credit_trust_shards[(workspace_id, shard)]
                if not (override and override.identity_bypass):
                    row["trust_tier"] = min(int(row["trust_tier"] or 0), 1)
                row["trust_computed_at"] = now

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
        with self._lock:
            user = self.users.get(user_id)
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
            if was_approved and normalized is not IdentityVerificationStatus.APPROVED:
                self._demote_owner_locked(user_id, now=dt.datetime.now(dt.UTC))
            return user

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
        with self._lock:
            marker = ("veriff", event_id)
            if marker in self.webhook_events:
                return "replayed"
            self.webhook_events.add(marker)
            user = self.users.get(user_id)
            if user is None or user.veriff_session_id != session_id:
                return "ignored"
            self.set_user_identity_status(
                user_id,
                status=status,
                decision_code=decision_code,
                decision_reason=decision_reason,
                decision_reason_code=decision_reason_code,
                verified_name=verified_name,
            )
            return "applied"

    def process_trust_demotion_remainders(self, *, limit: int = 25) -> int:
        with self._lock:
            completed = 0
            for owner_user_id, workspace_id in sorted(self.trust_demotion_remainders)[:limit]:
                account = self.credits.get(workspace_id)
                if account is not None:
                    override = self.trust_overrides.get(workspace_id)
                    for shard in range(account.shard_count):
                        row = self.credit_trust_shards[(workspace_id, shard)]
                        if not (override and override.identity_bypass):
                            row["trust_tier"] = min(int(row["trust_tier"] or 0), 1)
                        row["trust_computed_at"] = dt.datetime.now(dt.UTC)
                self.trust_demotion_remainders.discard((owner_user_id, workspace_id))
                completed += 1
            return completed

    def begin_phone_verification(
        self, user_id: str, phone: str, channel: str | None = None
    ) -> tuple[str, User] | None:
        with self._lock:
            user = self.users.get(user_id)
            if user is None:
                return None
            code = phone_verification.begin(user, phone, channel=channel)
            return code, user

    def confirm_phone_verification(self, user_id: str, code: str) -> tuple[str, User | None]:
        with self._lock:
            user = self.users.get(user_id)
            if user is None:
                return "no_pending", None
            result = phone_verification.confirm(user, code)
            return result.status, user

    def cancel_phone_verification(self, user_id: str) -> User | None:
        with self._lock:
            user = self.users.get(user_id)
            if user is None:
                return None
            phone_verification.cancel_pending(user)
            return user

    def set_user_phone_last_refused(self, user_id: str, phone: str) -> User | None:
        with self._lock:
            user = self.users.get(user_id)
            if user is None:
                return None
            user.phone_last_refused = phone
            return user

    def set_user_github_identity(
        self, user_id: str, login: str, account_created_at: str | None
    ) -> User | None:
        with self._lock:
            user = self.users.get(user_id)
            if user is None:
                return None
            user.github_login = login
            user.github_account_created_at = account_created_at
            return user

    def set_user_paypal_payer_match(self, user_id: str, matches: bool) -> User | None:
        with self._lock:
            user = self.users.get(user_id)
            if user is None:
                return None
            user.paypal_payer_email_matches = matches
            return user

    def clear_user_phone(self, user_id: str) -> User | None:
        with self._lock:
            user = self.users.get(user_id)
            if user is None:
                return None
            phone_verification.clear(user)
            return user

    def _resolve_user_identifier(self, identifier: str) -> str | None:
        if identifier in self.users:
            return identifier
        return self.user_ids_by_email.get(_normalize_email(identifier))

    # API key + per-key spend cap. The actual logic lives in
    # storage_keys.InMemoryApiKeys; these methods are thin delegations to
    # keep the Store Protocol surface stable.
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
        )

    def get_key_by_hash(self, key_hash: str) -> ApiKey | None:
        return self.api_keys.get_by_hash(key_hash)

    def typed_key_usage(
        self,
        key_hash: str,
        *,
        allow_stale: bool = False,
    ) -> dict[str, Any] | None:
        """InMemory twin of the Spanner typed point-read: lifetime counters are
        already live on the ApiKey; windows come from the lazy snapshot."""
        from trusted_router.spend_windows import utcnow, window_floors

        key = self.api_keys.get_by_hash(key_hash)
        if key is None:
            return None
        with self.api_keys._lock:  # no usage is booked after this reading of the clock
            now = utcnow()
            return {
                "usage": key.usage_microdollars,
                "byok_usage": key.byok_usage_microdollars,
                "reserved": key.reserved_microdollars,
                "windows": self.api_keys.window_usage_snapshot(key_hash, now=now),
                "window_starts": window_floors(now),
            }

    def upsert_federated_api_key(self, record: dict[str, Any]) -> ApiKey:
        """Persist a key record resolved from the home plane.

        Identity only. The record carries NO salt/secret_hash (a peer never
        holds home-issued key material) and NO credits — a federated key
        seeds at ZERO local balance, because copying a balance mints money.
        Spending on this plane requires an explicit transfer.

        The shadow workspace is materialized under the SAME lock as the key.
        A key without its workspace 403s on every request (the authorize path
        reads the workspace before it reads credits), so the pair must appear
        together — the InMemory twin of the Postgres single transaction.
        """
        key = federated_api_key_from_record(record)
        workspace = federated_workspace_from_record(record)
        with self._lock:
            if not workspace.id:
                raise ValueError("federated record carries no workspace_id")
            existing = self.workspaces.get(workspace.id)
            if existing is not None and not existing.federated_home:
                # Directory collision: a real local workspace already owns
                # this id. Overwriting it would replace a tenant with an
                # ownerless shadow. See the Postgres twin for the reasoning.
                raise StoreConflict(
                    f"workspace {workspace.id} exists locally and is not federated; "
                    "refusing to overwrite it with a federated shadow"
                )
            if existing is not None:
                workspace = refreshed_shadow(existing, workspace)
            self.workspaces[workspace.id] = workspace
            # setdefault, NOT assignment: re-federating a key must never reset
            # a balance a completed credit transfer already funded.
            self.credits.setdefault(workspace.id, CreditAccount(workspace_id=workspace.id))
            self.credit_money.setdefault(workspace.id, CreditMoney())
            # The database stores keep money and trust columns in one row, so a
            # shadow that can be paid can also be latched; here they are apart.
            for shard in range(self.credits[workspace.id].shard_count):
                self.credit_trust_shards.setdefault((workspace.id, shard), _new_trust_shard())
            # BOTH the entity and its lookup index. Writing only `keys` made
            # the first federated request work (the resolve returns the record
            # directly) and every one after it miss — the same defect the
            # Postgres backend had, because I wrote both by hand instead of
            # going through one shared helper.
            self.api_keys.keys[key.hash] = key
            self.api_keys.key_ids_by_lookup_hash[key.lookup_hash] = key.hash
            return key

    def get_key_by_lookup_hash(self, lookup_hash: str) -> ApiKey | None:
        return self.api_keys.get_by_lookup_hash(lookup_hash)

    def get_key_by_raw(self, raw_key: str) -> ApiKey | None:
        return self.api_keys.get_by_raw(raw_key)

    def api_key_auth_context(self, raw_key: str) -> ApiKeyAuthContext | None:
        """Resolve the key and its workspace atomically, without a cache."""
        with self._lock:
            api_key = self.api_keys.get_by_raw(raw_key)
            if api_key is None:
                return None
            workspace = self.workspaces.get(api_key.workspace_id)
            if workspace is not None and workspace.deleted:
                workspace = None
            creator = self.users.get(api_key.creator_user_id or "")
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
        self.api_keys.record_chat_browser_key(workspace_id, user_id, key_hash, expires_at=expires_at)

    def chat_browser_key_hashes(self, workspace_id: str, user_id: str) -> list[str]:
        return self.api_keys.chat_browser_key_hashes(workspace_id, user_id)

    def list_chat_browser_keys(
        self, workspace_id: str, user_id: str, *, key_hashes: list[str] | None = None,
    ) -> list[ApiKeyUsageSnapshot]:
        return self.api_keys.list_chat_browser_keys(workspace_id, user_id, key_hashes=key_hashes)

    def forget_chat_browser_keys(
        self, workspace_id: str, user_id: str, key_hashes: list[str],
    ) -> None:
        self.api_keys.forget_chat_browser_keys(workspace_id, user_id, key_hashes)

    def forget_expired_chat_browser_keys(
        self, workspace_id: str, user_id: str, *, expired_before: str,
    ) -> None:
        self.api_keys.forget_expired_chat_browser_keys(
            workspace_id, user_id, expired_before=expired_before,
        )

    def delete_key(self, key_hash: str) -> bool:
        return self.api_keys.delete(key_hash)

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

    def supports_key_writes(self) -> bool:
        return True

    def workspace_owner_usernames(self, workspace_ids: list[str]) -> dict[str, str | None]:
        with self._lock:
            return {
                wid: user.username if (workspace := self.workspaces.get(wid)) is not None
                and (user := self.users.get(workspace.owner_user_id)) is not None else None
                for wid in workspace_ids
            }

    def supports_user_credit_transfers(self) -> bool:
        return True

    def update_key(self, key_hash: str, patch: dict[str, Any]) -> ApiKey | None:
        return self.api_keys.update(key_hash, patch)

    # BYOK delegates to storage_byok.InMemoryByok.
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

    def delete_byok_provider(self, workspace_id: str, provider: str) -> bool:
        return self.byok_store.delete(workspace_id, provider)

    def get_company_affiliation_document(self, document_id: str) -> dict[str, Any] | None:
        with self._lock:
            return copy.deepcopy(self._company_affiliation_documents.get(document_id))

    def get_company_affiliation_directory(self) -> Any:
        from trusted_router.company_affiliations import directory_for_store

        return directory_for_store(self)

    def publish_company_affiliation_documents(
        self, documents: dict[str, dict[str, Any]], *, expected_revision: str | None,
    ) -> None:
        from trusted_router.company_affiliations import validate_documents

        validate_documents(documents)
        with self._lock:
            current = self._company_affiliation_documents.get("current", {})
            if current.get("revision") != expected_revision:
                raise StoreConflict("Company affiliation directory changed during import")
            self._company_affiliation_documents.update(copy.deepcopy(documents))
            self._company_affiliation_directory = None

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
            other_model_exists=lambda model_id: self.user_model_store.get(model_id) is not None,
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
            other_model_exists=lambda candidate_id: (
                self.user_model_store.get(candidate_id) is not None
            ),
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
            other_model_exists=lambda model_id: self.custom_model_store.get(model_id) is not None,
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
            other_model_exists=lambda candidate_id: (
                self.custom_model_store.get(candidate_id) is not None
            ),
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

    def apply_federated_usage(
        self,
        *,
        source_plane: str,
        authorization_id: str,
        workspace_id: str,
        cost_microdollars: int,
        daily_cap_microdollars: int,
    ) -> str:
        """HOME side of deferred settlement: book a peer's recorded debt.

        Outcomes (strings, matched by the route):
          applied            first application; usage booked
          already            replay of the SAME terms; nothing booked again
          conflict           same id, DIFFERENT terms; nothing booked, ever
          workspace_unknown  no such workspace here
          clamped            per-(plane, workspace) daily cap would be
                             exceeded; nothing recorded — the row stays
                             pending on the peer and retries tomorrow

        Debit-only by construction: the only mutation is total_usage UP.
        The clamp is checked BEFORE the claim is recorded, so a clamped row
        leaves no residue and can apply cleanly later. The window is keyed by
        THIS plane's clock — a peer-supplied timestamp choosing its own
        window would let a compromised peer spread a burst across days.
        """
        from trusted_router.spend_windows import utcnow

        cost = int(cost_microdollars)
        if cost <= 0:
            raise ValueError("cost_microdollars must be positive")
        claim_key = (source_plane, authorization_id)
        window_key = (source_plane, workspace_id, utcnow().date().isoformat())
        with self._lock:
            existing = self.federated_settlement_claims.get(claim_key)
            if existing is not None:
                if (
                    existing["workspace_id"] == workspace_id
                    and existing["cost_microdollars"] == cost
                ):
                    return "already"
                return "conflict"
            if self.workspaces.get(workspace_id) is None:
                return "workspace_unknown"
            applied_today = self.federated_settlement_windows.get(window_key, 0)
            if applied_today + cost > int(daily_cap_microdollars):
                return "clamped"
            self.federated_settlement_claims[claim_key] = {
                "workspace_id": workspace_id,
                "cost_microdollars": cost,
            }
            self.federated_settlement_windows[window_key] = applied_today + cost
            money = self.credit_money.setdefault(workspace_id, CreditMoney())
            money.total_usage_microdollars += cost
            return "applied"

    def list_workspace_trust_events(self, workspace_id: str, *, limit: int) -> list[TrustEvent]:
        with self._lock:
            return [row for (ws, _), row in self.trust_events.items() if ws == workspace_id][:limit]

    def credit_event_recorded(self, event_id: str) -> bool:
        with self._lock:
            return event_id in self.stripe_events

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
        with self._lock:
            # Serialize eligibility with the grant and ownership/deletion updates.
            # Omitted by existing payment callers to preserve their semantics.
            if required_owner_user_id is not None:
                workspace = self.workspaces.get(workspace_id)
                if (workspace is None or workspace.deleted
                        or workspace.owner_user_id != required_owner_user_id):
                    raise ValueError("credit_workspace_owner_mismatch")
            if event_id in self.stripe_events:
                return False
            money = self.credit_money.get(workspace_id)
            if money is None:
                raise ValueError("credit_account_not_found")
            trust_event = payment_or_grant_event(
                workspace_id,
                event_id,
                amount_microdollars,
                provenance,
                recorded_at=dt.datetime.now(dt.UTC),
                payment_amount_microdollars=payment_amount_microdollars,
                currency=currency,
            )
            if trust_event.kind == "payment" and any(
                existing.kind == "payment"
                and existing.provider == trust_event.provider
                and existing.original_payment_ref == trust_event.original_payment_ref
                for existing in self.trust_events.values()
            ):
                self.stripe_events.add(event_id)
                return False
            self.stripe_events.add(event_id)
            self.trust_events[(workspace_id, event_id)] = trust_event
            available = int(amount_microdollars)
            # Money coming in repays a negative balance first, and only what
            # is left goes to unrecovered payment claims (fast-admission design
            # section 4.7, as the Spanner store's credit rows do).
            headroom = (
                money.total_credits_microdollars
                - money.total_usage_microdollars
                - money.reserved_microdollars
            )
            repaid = min(max(available, 0), max(-headroom, 0))
            money.total_credits_microdollars += repaid
            available -= repaid
            for payment in sorted(
                (
                    row
                    for row in self.trust_events.values()
                    if row.workspace_id == workspace_id
                    and row.kind == "payment"
                    and int(row.unrecovered_micro or 0) > 0
                ),
                key=lambda row: (row.occurred_at, row.event_id),
            ):
                take = min(available, int(payment.unrecovered_micro or 0))
                if take == 0:
                    break
                payment.recovered_micro = int(payment.recovered_micro or 0) + take
                payment.unrecovered_micro = int(payment.unrecovered_micro or 0) - take
                payment.debit_status = (
                    "debited" if payment.unrecovered_micro == 0 else "partial"
                )
                available -= take
            money.total_credits_microdollars += available
            self._sync_principal_recovery_pause_locked(workspace_id)
            for key, inbox in sorted(
                tuple(self.trust_inbox.items()),
                key=lambda item: (item[1].received_at, item[1].adverse_ref),
            ):
                pending = adverse_event_from_payload(inbox.payload)
                if (
                    pending.provider == provenance.provider
                    and pending.original_payment_ref == provenance.external_ref
                ):
                    self._apply_adverse_trust_event_locked(pending)
                    del self.trust_inbox[key]
            if lifetime_topup_user_id is not None:
                self.lifetime_topups[lifetime_topup_user_id] = self.lifetime_topups.get(
                    lifetime_topup_user_id, 0
                ) + int(amount_microdollars)
            return True

    def _sync_principal_recovery_pause_locked(self, workspace_id: str) -> None:
        workspace = self.workspaces.get(workspace_id)
        if workspace is None:
            return
        debt = any(
            row.workspace_id == workspace_id
            and row.kind == "payment"
            and int(row.unrecovered_micro or 0) > 0
            for row in self.trust_events.values()
        )
        causes = set(workspace.billing_pause_causes)
        if debt:
            causes.add("principal_recovery")
        else:
            causes.discard("principal_recovery")
        workspace.billing_pause_causes = sorted(causes)
        workspace.billing_paused = bool(causes)
        if debt:
            workspace.billing_pause_reason = "principal_recovery"
        elif not causes and workspace.billing_pause_reason == "principal_recovery":
            workspace.billing_pause_reason = ""

    def _apply_adverse_trust_event_locked(
        self, event: AdverseTrustEvent
    ) -> AdverseTrustResult | None:
        payment = next(
            (
                row
                for row in self.trust_events.values()
                if row.kind == "payment"
                and row.provider == event.provider
                and row.original_payment_ref == event.original_payment_ref
            ),
            None,
        )
        if payment is None:
            return None
        existing = next(
            (
                row
                for row in self.trust_events.values()
                if row.provider == event.provider and row.adverse_ref == event.adverse_ref
            ),
            None,
        )
        if existing is not None and existing.kind != event.kind:
            return AdverseTrustResult(
                "illegal", workspace_id=payment.workspace_id, provider=event.provider
            )
        now = dt.datetime.now(dt.UTC)
        if adverse_event_latches(event):
            # The same write-once latch the Spanner and Postgres writers set,
            # at the same point: a stale or repeated observation is evidence too.
            for shard in range(self.credits[payment.workspace_id].shard_count):
                row = self.credit_trust_shards[(payment.workspace_id, shard)]
                row["trust_latched_at"] = row["trust_latched_at"] or now
        transition = adverse_transition_outcome(
            kind=event.kind,
            old_status=existing.lifecycle_status if existing else None,
            old_watermark=existing.provider_ordering_watermark if existing else None,
            new_status=event.lifecycle_status,
            new_watermark=event.provider_ordering_watermark,
        )
        if (
            transition == "replay"
            and existing is not None
            and adverse_restamp_wins(existing.provider_ordering_watermark, event)
        ):
            # Same status, later Stripe Event: restamp without moving money.
            existing.occurred_at = event.occurred_at
            existing.provider_subtype = event.provider_subtype
            existing.provider_ordering_watermark = event.provider_ordering_watermark
        if transition != "applied":
            return AdverseTrustResult(
                transition,
                payment.workspace_id,
                int(payment.recovery_target or 0),
                int(payment.recovered_micro or 0),
                int(payment.unrecovered_micro or 0),
                event.provider,
            )
        if existing is None:
            existing = TrustEvent(
                payment.workspace_id,
                event.event_id,
                event.kind,
                event.provider,
                event.amount_micro,
                event.original_payment_ref,
                event.adverse_ref,
                event.occurred_at,
                now,
                payment.payment_amount_micro,
                payment.currency,
                payment.credited_micro,
                None,
                event.provider_subtype,
                event.lifecycle_status,
                None,
                None,
                None,
                None,
                event.provider_ordering_watermark,
            )
            self.trust_events[(payment.workspace_id, event.event_id)] = existing
        else:
            existing.amount_micro = event.amount_micro
            existing.occurred_at = event.occurred_at
            existing.recorded_at = now
            existing.provider_subtype = event.provider_subtype
            existing.lifecycle_status = event.lifecycle_status
            existing.provider_ordering_watermark = event.provider_ordering_watermark
        adverse = [
            row
            for row in self.trust_events.values()
            if row.workspace_id == payment.workspace_id
            and row.provider == payment.provider
            and row.original_payment_ref == payment.original_payment_ref
            and row.kind != "payment"
        ]
        target, net_refunded = payment_recovery_target(payment, adverse)
        recovered = int(payment.recovered_micro or 0)
        unrecovered = int(payment.unrecovered_micro or 0)
        if int(payment.recovery_target or 0) != recovered + unrecovered:
            raise RuntimeError("payment recovery invariant violated")
        delta = target - int(payment.recovery_target or 0)
        money = self.credit_money[payment.workspace_id]
        if delta > 0:
            safe = max(
                0,
                money.total_credits_microdollars
                - money.total_usage_microdollars
                - money.reserved_microdollars,
            )
            debit = min(delta, safe)
            money.total_credits_microdollars -= debit
            recovered += debit
            unrecovered += delta - debit
        elif delta < 0:
            decrease = -delta
            canceled = min(decrease, unrecovered)
            unrecovered -= canceled
            restore = min(decrease - canceled, recovered)
            recovered -= restore
            money.total_credits_microdollars += restore
        payment.recovery_target = target
        payment.recovered_micro = recovered
        payment.unrecovered_micro = unrecovered
        payment.cumulative_refunded = net_refunded
        payment.debit_status = (
            "debited" if unrecovered == 0 else ("unrecovered" if recovered == 0 else "partial")
        )
        existing.recovery_target = target
        existing.cumulative_refunded = net_refunded
        existing.unrecovered_micro = unrecovered
        existing.debit_status = payment.debit_status
        self._sync_principal_recovery_pause_locked(payment.workspace_id)
        return AdverseTrustResult(
            "applied",
            payment.workspace_id,
            target,
            recovered,
            unrecovered,
            event.provider,
        )

    def record_adverse_trust_event(self, event: AdverseTrustEvent) -> AdverseTrustResult:
        validate_adverse_event(event)
        with self._lock:
            resolved_event = event
            result = self._apply_adverse_trust_event_locked(resolved_event)
            if result is None and event.provider == "stripe":
                x402_event = dataclasses.replace(event, provider="x402")
                x402_result = self._apply_adverse_trust_event_locked(x402_event)
                if x402_result is not None:
                    resolved_event = x402_event
                    result = x402_result
            if result is not None:
                resolved = result
            else:
                from trusted_router.services.provider_trust import provider_inbox_key

                inbox_key = provider_inbox_key(resolved_event)
                waiting = self.trust_inbox.setdefault(
                    (resolved_event.provider, inbox_key),
                    TrustInboxRow(
                        resolved_event.provider,
                        inbox_key,
                        adverse_event_payload(resolved_event),
                        dt.datetime.now(dt.UTC),
                    ),
                )
                marked = mark_waiting_payload(waiting.payload, resolved_event)
                if marked is not None:
                    self.trust_inbox[(resolved_event.provider, inbox_key)] = dataclasses.replace(
                        waiting, payload=marked
                    )
                resolved = AdverseTrustResult("inbox", provider=resolved_event.provider)
        if resolved.unrecovered_micro > 0 and resolved.workspace_id is not None:
            from trusted_router.services.trust_recovery import (
                alert_unrecovered_principal,
            )

            alert_unrecovered_principal(resolved, self)
        return resolved

    def list_stale_trust_inbox(
        self, *, older_than: dt.datetime
    ) -> tuple[TrustInboxRow, ...]:
        with self._lock:
            return tuple(
                sorted(
                    (row for row in self.trust_inbox.values() if row.received_at < older_than
                     and f"{row.provider}:{row.adverse_ref}" not in self.trust_inbox_resolutions),
                    key=lambda row: (row.received_at, row.provider, row.adverse_ref),
                )
            )

    # Earnings & movement primitives -----------------------------------------

    @staticmethod
    def _positive_money_amount(amount_microdollars: int) -> int:
        amount = int(amount_microdollars)
        if amount <= 0:
            raise ValueError("amount_must_be_positive")
        return amount

    def _pool_counters(self, key: ApiKey | None) -> list[pool_budget.Counter]:
        if key is None:
            return []
        windows = self.api_keys.window_usage.get(key.hash, {})
        return [pool_budget.Counter(
            0, key.limit_microdollars, key.usage_microdollars, key.byok_usage_microdollars,
            key.reserved_microdollars, key.include_byok_in_limit,
            {w: (windows[w][0], windows[w][1]) if w in windows else (None, 0)
             for w in pool_budget.WINDOWS},
        )]

    def _save_pool_counter(self, key: ApiKey, row: pool_budget.Counter) -> None:
        key.usage_microdollars = row.usage
        self.api_keys.window_usage[key.hash] = {
            w: [start, used] for w, (start, used) in row.windows.items() if start is not None
        }

    def settle_pool_key(
        self, workspace_id: str, key_hash: str, event_id: str, held: int, actual: int,
    ) -> None:
        with self._lock:
            budget = pool_budget.pending(self._pool_holds.get(event_id), workspace_id, key_hash, held, actual)
            if budget is None:
                return
            key = self.api_keys.keys.get(key_hash)
            if key is not None and pool_budget.settle_shards(key, budget, held, actual):
                rows = self._pool_counters(key)
                if pool_budget.settle(rows, budget, held, actual):
                    self._save_pool_counter(key, rows[0])
            budget["actual"] = actual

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
        with self._lock:
            if event_id in self.stripe_events:
                return "refused" if event_id in self.refused_debit_events else "duplicate"
            money = self.credit_money.get(workspace_id)
            available = (
                -1
                if money is None
                else money.total_credits_microdollars
                - money.total_usage_microdollars
                - money.reserved_microdollars
            )
            if money is None or available < amount:
                if remember_refusal:
                    self.stripe_events.add(event_id)
                    self.refused_debit_events.add(event_id)
                    return "refused"
                return "insufficient"
            if pool_key_hash is not None:
                key = self.api_keys.keys.get(pool_key_hash)
                needed = pool_budget.counters_needed(key, workspace_id, pool_key_hash)
                rows = self._pool_counters(key) if needed else []
                budget = pool_budget.reserve(key, rows, workspace_id, pool_key_hash, amount, pool_budget.clock())
                if budget is None or key is None:
                    self.stripe_events.add(event_id)
                    self.refused_debit_events.add(event_id)
                    return "refused"
                if budget["parts"]:
                    self._save_pool_counter(key, rows[0])
                self._pool_holds[event_id] = {"workspace_id": workspace_id, "pool_budget": budget}
            money.total_credits_microdollars -= amount
            self.stripe_events.add(event_id)
            self.credit_movements[(workspace_id, event_id)] = CreditMovement(
                account_id=workspace_id,
                movement_id=event_id,
                kind=kind,
                amount_microdollars=-amount,
                custom_model_id=custom_model_id,
                authorization_id=authorization_id,
            )
            return "accepted"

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
        account_id = f"user:{user_id}"
        is_app_markup = event_id.startswith("app_markup_payout:")
        is_custom_markup = event_id.startswith("custom_model_markup_payout:")
        with self._lock:
            if event_id in self.stripe_events:
                return False
            earned, transferred = self.earnings_money.get(user_id, (0, 0))
            self.earnings_money[user_id] = (earned + amount, transferred)
            self.stripe_events.add(event_id)
            self.credit_movements[(account_id, event_id)] = CreditMovement(
                account_id=account_id,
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
            )
            return True

    def transfer_earnings_to_workspace(
        self,
        user_id: str,
        workspace_id: str,
        amount_microdollars: int,
        event_id: str,
    ) -> str:
        amount = self._positive_money_amount(amount_microdollars)
        user_account_id = f"user:{user_id}"
        with self._lock:
            if event_id in self.stripe_events:
                return "duplicate"
            earned, transferred = self.earnings_money.get(user_id, (0, 0))
            if earned - transferred < amount:
                return "insufficient"
            money = self.credit_money.get(workspace_id)
            if money is None:
                raise ValueError("credit_account_not_found")
            self.earnings_money[user_id] = (earned, transferred + amount)
            money.total_credits_microdollars += amount
            self.stripe_events.add(event_id)
            created_at = iso_now()
            recorded_at = dt.datetime.now(dt.UTC)
            self.trust_events[(workspace_id, event_id)] = payment_or_grant_event(
                workspace_id,
                event_id,
                amount,
                CreditProvenance("grant", "system", None, recorded_at),
                recorded_at=recorded_at,
            )
            self.credit_movements[(user_account_id, event_id)] = CreditMovement(
                account_id=user_account_id,
                movement_id=event_id,
                kind="earnings_transfer_out",
                amount_microdollars=-amount,
                counterparty_account_id=workspace_id,
                created_at=created_at,
            )
            self.credit_movements[(workspace_id, event_id)] = CreditMovement(
                account_id=workspace_id,
                movement_id=event_id,
                kind="earnings_transfer_in",
                amount_microdollars=amount,
                counterparty_account_id=user_account_id,
                created_at=created_at,
            )
            return "accepted"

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
        """Move spendable credit between workspaces in one locked transaction."""
        amount = self._positive_money_amount(amount_microdollars)
        cap = self._positive_money_amount(daily_cap_microdollars)
        occurred_at = (now or dt.datetime.now(dt.UTC)).astimezone(dt.UTC).replace(microsecond=0)
        created_at = occurred_at.isoformat().replace("+00:00", "Z")
        day_start = occurred_at.replace(hour=0, minute=0, second=0, microsecond=0)
        with self._lock:
            if any(self.workspaces[wid].billing_pause_causes for wid in (sender_workspace_id, recipient_workspace_id)):
                return "paused", None
            existing = self.credit_movements.get((sender_workspace_id, transfer_id))
            if existing is not None:
                if existing.kind != "user_transfer_out":
                    raise RuntimeError("credit transfer id collides with another movement")
                return "duplicate", existing
            counter_id = (self.workspaces[sender_workspace_id].owner_user_id, day_start.date().isoformat())
            sent_today = self.user_transfer_daily.get(counter_id, 0)
            if sent_today + amount > cap:
                return "daily_limit", None
            sender = self.credit_money.get(sender_workspace_id)
            recipient = self.credit_money.get(recipient_workspace_id)
            if recipient is None:
                raise ValueError("credit_account_not_found")
            available = (
                -1
                if sender is None
                else sender.total_credits_microdollars
                - sender.total_usage_microdollars
                - sender.reserved_microdollars
            )
            if sender is None or available < amount:
                return "insufficient", None
            sender_before = sender.total_credits_microdollars
            recipient_before = recipient.total_credits_microdollars
            try:
                sender.total_credits_microdollars -= amount
                recipient.total_credits_microdollars += amount
                outgoing = CreditMovement(
                    account_id=sender_workspace_id,
                    movement_id=transfer_id,
                    kind="user_transfer_out",
                    amount_microdollars=-amount,
                    counterparty_account_id=recipient_workspace_id,
                    created_at=created_at,
                )
                incoming = CreditMovement(
                    account_id=recipient_workspace_id,
                    movement_id=transfer_id,
                    kind="user_transfer_in",
                    amount_microdollars=amount,
                    counterparty_account_id=sender_workspace_id,
                    created_at=created_at,
                )
                self.credit_movements[(sender_workspace_id, transfer_id)] = outgoing
                self.credit_movements[(recipient_workspace_id, transfer_id)] = incoming
                self.user_transfer_daily[counter_id] = sent_today + amount
            except BaseException:
                sender.total_credits_microdollars = sender_before
                recipient.total_credits_microdollars = recipient_before
                self.credit_movements.pop((sender_workspace_id, transfer_id), None)
                self.credit_movements.pop((recipient_workspace_id, transfer_id), None)
                self.user_transfer_daily[counter_id] = sent_today
                raise
            return "accepted", outgoing

    def get_routable_payout_profile(
        self,
        user_id: str,
    ) -> RoutablePayoutProfile | None:
        with self._lock:
            return self.routable_payout_profiles.get(user_id)

    def get_routable_payout_profile_by_company(
        self,
        routable_company_id: str,
    ) -> RoutablePayoutProfile | None:
        with self._lock:
            user_id = self.routable_payout_profile_users_by_company.get(
                routable_company_id
            )
            return (
                None
                if user_id is None
                else self.routable_payout_profiles.get(user_id)
            )

    def upsert_routable_payout_profile(
        self,
        profile: RoutablePayoutProfile,
    ) -> RoutablePayoutProfile:
        with self._lock:
            existing_user_id = self.routable_payout_profile_users_by_company.get(
                profile.routable_company_id
            )
            if existing_user_id is not None and existing_user_id != profile.user_id:
                raise StoreConflict("Routable company is already linked to another user")
            previous = self.routable_payout_profiles.get(profile.user_id)
            if (
                previous is not None
                and previous.routable_company_id != profile.routable_company_id
            ):
                self.routable_payout_profile_users_by_company.pop(
                    previous.routable_company_id,
                    None,
                )
            self.routable_payout_profiles[profile.user_id] = profile
            self.routable_payout_profile_users_by_company[
                profile.routable_company_id
            ] = profile.user_id
            return profile

    def reserve_earnings_cashout(
        self,
        cashout: EarningsCashout,
        *,
        idempotency_entity_id: str,
    ) -> tuple[str, EarningsCashout | None]:
        amount = self._positive_money_amount(cashout.amount_microdollars)
        key = (cashout.user_id, cashout.id)
        with self._lock:
            previous = self.earnings_cashout_idempotency.get(idempotency_entity_id)
            if previous is not None:
                fingerprint, user_id, payout_id = previous
                if fingerprint != cashout.idempotency_fingerprint:
                    return "conflict", None
                existing = self.earnings_cashouts.get((user_id, payout_id))
                if existing is None:
                    raise StoreConflict("cash-out idempotency record lost its payout")
                return "duplicate", existing
            if key in self.earnings_cashouts:
                return "conflict", None
            external_owner = self.earnings_cashouts_by_external_id.get(cashout.external_id)
            if external_owner is not None and external_owner != key:
                return "conflict", None
            earned, transferred = self.earnings_money.get(cashout.user_id, (0, 0))
            if earned - transferred < amount:
                return "insufficient", None
            self.earnings_money[cashout.user_id] = (earned, transferred + amount)
            self.earnings_cashouts[key] = cashout
            self.earnings_cashouts_by_external_id[cashout.external_id] = key
            self.earnings_cashout_idempotency[idempotency_entity_id] = (
                cashout.idempotency_fingerprint,
                cashout.user_id,
                cashout.id,
            )
            movement_id = f"earnings_cashout:{cashout.id}"
            self.credit_movements[(f"user:{cashout.user_id}", movement_id)] = (
                CreditMovement(
                    account_id=f"user:{cashout.user_id}",
                    movement_id=movement_id,
                    kind="earnings_cashout_reserved",
                    amount_microdollars=-amount,
                    counterparty_account_id="routable",
                    created_at=cashout.created_at,
                )
            )
            return "accepted", cashout

    def get_earnings_cashout(
        self,
        user_id: str,
        payout_id: str,
    ) -> EarningsCashout | None:
        with self._lock:
            return self.earnings_cashouts.get((user_id, payout_id))

    def get_earnings_cashout_by_routable_payable(
        self,
        routable_payable_id: str,
    ) -> EarningsCashout | None:
        with self._lock:
            key = self.earnings_cashouts_by_routable_payable.get(
                routable_payable_id
            )
            return None if key is None else self.earnings_cashouts.get(key)

    def get_earnings_cashout_by_external_id(
        self,
        external_id: str,
    ) -> EarningsCashout | None:
        with self._lock:
            key = self.earnings_cashouts_by_external_id.get(external_id)
            return None if key is None else self.earnings_cashouts.get(key)

    def list_earnings_cashouts(
        self,
        user_id: str,
        *,
        limit: int = 50,
    ) -> list[EarningsCashout]:
        with self._lock:
            records = [
                record
                for (owner_user_id, _), record in self.earnings_cashouts.items()
                if owner_user_id == user_id
            ]
        records.sort(key=lambda record: (record.created_at, record.id), reverse=True)
        return records[: max(0, min(int(limit), 100))]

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
        with self._lock:
            key = (user_id, payout_id)
            existing = self.earnings_cashouts.get(key)
            if existing is None:
                return None
            if increment_attempts and not existing.can_submit_payable():
                return existing
            payable_id = routable_payable_id or existing.routable_payable_id
            if payable_id:
                owner = self.earnings_cashouts_by_routable_payable.get(payable_id)
                if owner is not None and owner != key:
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
                earned, transferred = self.earnings_money.get(user_id, (0, 0))
                self.earnings_money[user_id] = (
                    earned,
                    transferred + existing.amount_microdollars,
                )
                balance_revision += 1
                balance_status = (
                    "paid" if routable_status in ROUTABLE_PAID_STATUSES else "reserved"
                )
                movement_id = (
                    f"earnings_cashout_reinstated:{payout_id}:{balance_revision}"
                )
                self.credit_movements[(f"user:{user_id}", movement_id)] = CreditMovement(
                    account_id=f"user:{user_id}",
                    movement_id=movement_id,
                    kind="earnings_cashout_reinstated",
                    amount_microdollars=-existing.amount_microdollars,
                    counterparty_account_id="routable",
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
            self.earnings_cashouts[key] = updated
            if payable_id:
                self.earnings_cashouts_by_routable_payable[payable_id] = key
            return updated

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
        with self._lock:
            key = (user_id, payout_id)
            existing = self.earnings_cashouts.get(key)
            if existing is None:
                return "not_found", None
            if existing.balance_status == "released":
                return "duplicate", existing
            if state == "rejected" and routable_status is None and not existing.can_release_rejected_create():
                return "unconfirmed", existing
            earned, transferred = self.earnings_money.get(user_id, (0, 0))
            if transferred < existing.amount_microdollars:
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
            self.earnings_money[user_id] = (
                earned,
                transferred - existing.amount_microdollars,
            )
            self.earnings_cashouts[key] = updated
            movement_id = (
                f"earnings_cashout_reversal:{payout_id}:{balance_revision}"
            )
            self.credit_movements[(f"user:{user_id}", movement_id)] = CreditMovement(
                account_id=f"user:{user_id}",
                movement_id=movement_id,
                kind="earnings_cashout_reversed",
                amount_microdollars=existing.amount_microdollars,
                counterparty_account_id="routable",
            )
            return "released", updated

    def ensure_earnings_account(self, user_id: str) -> None:
        with self._lock:
            self.earnings_money.setdefault(user_id, (0, 0))

    def earnings_summary(
        self,
        user_id: str,
        *,
        allow_stale: bool = False,
    ) -> dict[str, int]:
        with self._lock:
            earned, transferred = self.earnings_money.get(user_id, (0, 0))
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
        allowed = None if kinds is None else set(kinds)
        bounded = max(0, int(limit))
        before_timestamp = None if before is None else _parse_iso_timestamp(before)
        with self._lock:
            matches = [
                movement
                for (movement_account_id, _), movement in self.credit_movements.items()
                if movement_account_id == account_id
                and (allowed is None or movement.kind in allowed)
                and (
                    before_timestamp is None
                    or _parse_iso_timestamp(movement.created_at) < before_timestamp
                )
            ]
        matches.sort(
            key=lambda movement: (movement.created_at, movement.movement_id),
            reverse=True,
        )
        return matches[:bounded]

    def custom_model_earnings_by_model(
        self,
        user_id: str,
        *,
        since: str,
    ) -> dict[str, int]:
        totals: dict[str, int] = {}
        since_timestamp = _parse_iso_timestamp(since)
        with self._lock:
            for movement in self.credit_movements.values():
                if (
                    movement.account_id == f"user:{user_id}"
                    and movement.kind == "custom_model_payout"
                    and movement.custom_model_id is not None
                    and _parse_iso_timestamp(movement.created_at) >= since_timestamp
                ):
                    totals[movement.custom_model_id] = (
                        totals.get(movement.custom_model_id, 0) + movement.amount_microdollars
                    )
        return totals

    def get_lifetime_topup_microdollars(
        self,
        user_id: str,
        *,
        allow_stale: bool = False,
    ) -> int:
        with self._lock:
            return self.lifetime_topups.get(user_id, 0)

    def add_lifetime_topup(
        self,
        user_id: str,
        amount_microdollars: int,
        event_id: str,
    ) -> bool:
        amount = self._positive_money_amount(amount_microdollars)
        with self._lock:
            if event_id in self.stripe_events:
                return False
            self.stripe_events.add(event_id)
            self.lifetime_topups[user_id] = self.lifetime_topups.get(user_id, 0) + amount
            return True

    def update_auto_refill_settings(
        self,
        workspace_id: str,
        *,
        enabled: bool,
        threshold_microdollars: int,
        amount_microdollars: int,
    ) -> CreditAccount | None:
        """Update auto-refill thresholds. Caller validates ranges; the store
        refuses only a threshold at or above the amount (money.py). Disabling
        clears the schedule but keeps the saved Stripe customer/payment-method
        so re-enabling doesn't require re-onboarding."""
        check_auto_refill_settings(
            enabled=enabled,
            threshold_microdollars=threshold_microdollars,
            amount_microdollars=amount_microdollars,
        )
        with self._lock:
            account = self.credits.get(workspace_id)
            if account is None:
                return None
            if enabled and not account.auto_refill_enabled:
                # Turning auto-refill back on is the owner asking to try the card again.
                lift_decline_stop(account, end_wait=True)
            account.auto_refill_enabled = enabled
            account.auto_refill_threshold_microdollars = max(0, threshold_microdollars)
            account.auto_refill_amount_microdollars = max(0, amount_microdollars)
            return account

    def set_stripe_customer(
        self,
        workspace_id: str,
        *,
        customer_id: str,
        payment_method_id: str | None = None,
        reset_declines: Literal["", "keep_wait", "now"] = "",
    ) -> CreditAccount | None:
        """Record the Stripe customer + default off-session payment method
        captured during a Checkout session. Lets future auto-refills charge
        without re-prompting for a card."""
        with self._lock:
            account = self.credits.get(workspace_id)
            if account is None:
                return None
            account.stripe_customer_id = customer_id
            if payment_method_id is not None:
                if reset_declines and payment_method_id != account.stripe_payment_method_id:
                    # The owner saved a different card: try automatic charges again.
                    lift_decline_stop(account, end_wait=reset_declines == "now")
                account.stripe_payment_method_id = payment_method_id
            return account

    def clear_stripe_payment_method(self, workspace_id: str) -> CreditAccount | None:
        with self._lock:
            account = self.credits.get(workspace_id)
            if account is None:
                return None
            account.stripe_payment_method_id = None
            account.auto_refill_enabled = False
            account.last_auto_refill_at = iso_now()
            account.last_auto_refill_status = "disabled:payment_method_removed"
            return account

    def claim_auto_refill(
        self, expected: CreditAccount, *, candidate: str, payload_hash: str,
    ) -> tuple[str, str | None]:
        ws = expected.workspace_id
        with self._lock:
            account = self.credits.get(ws)
            balance = self.credit_money_snapshot(ws)
            if not account or balance is None:
                return "no_account", None
            reason, claim = decide_claim(
                account, expected, balance, self.refill_claims.get(ws), candidate=candidate,
                used=candidate in self.refill_trigger_keys, payload_hash=payload_hash,
                now=refill_now(),
            )
            if claim:
                self.refill_claims[ws] = claim
                self.refill_trigger_keys.add(claim.key)
                account.last_auto_refill_at = claim.dispatched_at
                account.last_auto_refill_status = "pending"
            return reason, claim.key if claim else None

    def record_auto_refill_outcome(
        self,
        workspace_id: str,
        *,
        status: str,
        attempt_key: str | None = None,
    ) -> CreditAccount | None:
        with self._lock:
            account = self.credits.get(workspace_id)
            if account is None:
                return None
            changed, claim = record_result(
                account, self.refill_claims.get(workspace_id), key=attempt_key,
                status=status, stamp=iso_now(),
            )
            if changed and claim:
                self.refill_claims[workspace_id] = claim
            return account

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
        with self._lock:
            updated = apply_topup_failure_notice(
                self.topup_failure_notices.get(workspace_id),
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
            self.topup_failure_notices[workspace_id] = updated
            return _clone_topup_failure_notice(updated)

    def record_topup_session_expired(
        self,
        workspace_id: str,
        *,
        payment_intent_id: str,
        now: dt.datetime,
        current_credits_microdollars: int,
    ) -> bool:
        with self._lock:
            notice, changed, should_enqueue = apply_topup_session_expired(
                self.topup_failure_notices.get(workspace_id),
                workspace_id,
                payment_intent_id=payment_intent_id,
                now=now,
                current_credits_microdollars=current_credits_microdollars,
            )
            if changed:
                self.topup_failure_notices[workspace_id] = notice
            return should_enqueue

    def get_topup_failure_notice(self, workspace_id: str) -> TopupFailureNotice | None:
        with self._lock:
            notice = self.topup_failure_notices.get(workspace_id)
            return _clone_topup_failure_notice(notice) if notice is not None else None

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
        with self._lock:
            notice = self.topup_failure_notices.get(workspace_id)
            if not can_claim_topup_failure_notice(
                notice,
                payment_intent_id=payment_intent_id,
                expected_failure_event_id=expected_failure_event_id,
                user_id=user_id,
                now=now,
            ):
                return None
            workspace = self.workspaces.get(workspace_id)
            if workspace is None or workspace.deleted:
                return None
            if not self.user_can_manage(user_id, workspace_id):
                return None
            user = self.users.get(user_id)
            if not topup_failure_recipient_eligible(user, expected_recipient_email):
                return None
            snapshot = self.credit_money_snapshot(workspace_id)
            if snapshot is None:
                return None
            claimed = apply_topup_failure_email_claim(
                notice,
                self.topup_failure_email_users.get(user_id),
                user_id,
                payment_intent_id,
                now,
                snapshot[0],
                expected_failure_event_id=expected_failure_event_id,
            )
            if claimed is None:
                return None
            updated_notice, updated_user, claim = claimed
            self.topup_failure_notices[workspace_id] = updated_notice
            self.topup_failure_email_users[user_id] = updated_user
            return claim

    def release_topup_failure_email_claim(
        self,
        workspace_id: str,
        user_id: str,
        payment_intent_id: str,
        *,
        claim_token: str,
        previous_last_sent_at: str | None,
    ) -> None:
        with self._lock:
            updated_notice, updated_user = apply_topup_failure_email_release(
                self.topup_failure_notices.get(workspace_id),
                self.topup_failure_email_users.get(user_id),
                workspace_id=workspace_id,
                payment_intent_id=payment_intent_id,
                claim_token=claim_token,
                previous_last_sent_at=previous_last_sent_at,
            )
            if updated_notice is not None:
                self.topup_failure_notices[workspace_id] = updated_notice
            if updated_user is not None:
                self.topup_failure_email_users[user_id] = updated_user

    def reserve(
        self,
        workspace_id: str,
        key_hash: str,
        amount_microdollars: int,
        *,
        idempotency_key: str | None = None,
        key_reserved_microdollars: int | None = None,
    ) -> Reservation:
        from trusted_router.storage_legacy_trust import BillingPausedError
        attempt_key_hold = (
            max(0, int(key_reserved_microdollars))
            if key_reserved_microdollars is not None else amount_microdollars
        )
        with self._lock:
            terminal_key = (workspace_id, key_hash, idempotency_key or "")
            # Only a keyed request has a pointer to be terminal; None must not alias "".
            terminal = idempotency_key is not None and terminal_key in self._paused_authorizations
            paused = self._legacy_paused(workspace_id) if trust_program_armed(self) else False
            if paused or terminal:
                if idempotency_key is not None:
                    existing_id = self.api_keys.reservation_id_by_idempotency_key.get(terminal_key)
                    existing = self.api_keys.reservations.get(existing_id) if existing_id is not None else None
                    if (
                        existing is not None
                        and existing.workspace_id == workspace_id
                        and existing.key_hash == key_hash
                    ):
                        self.refund(existing.id)
                    self._paused_authorizations.add(terminal_key)
                self.api_keys.refund_limit(key_hash, attempt_key_hold, usage_type=UsageType.CREDITS)
                raise BillingPausedError()
            reservation = self.api_keys.reserve(workspace_id, key_hash, amount_microdollars,
                                                idempotency_key=idempotency_key)
            if trust_program_armed(self):
                self._reservation_pause_epochs.setdefault(reservation.id, self._legacy_pause_epoch(workspace_id))
            return reservation

    def _legacy_pause_epoch(self, workspace_id: str) -> int:
        return max((int(row.get("pause_epoch") or 0) for (ws, _), row in self.credit_trust_shards.items()
                    if ws == workspace_id), default=0)

    def _legacy_paused(self, workspace_id: str) -> bool:
        workspace = self.workspaces.get(workspace_id)
        return any(row.get("billing_pause_causes") for (ws, _), row in self.credit_trust_shards.items()
                   if ws == workspace_id) or bool(workspace and (workspace.billing_paused or workspace.billing_pause_causes))

    def _recover_released_credit_locked(self, workspace_id: str) -> None:
        money = self.credit_money[workspace_id]
        available = max(0, money.total_credits_microdollars - money.total_usage_microdollars - money.reserved_microdollars)
        for payment in sorted((row for row in self.trust_events.values() if row.workspace_id == workspace_id
                               and row.kind == "payment" and int(row.unrecovered_micro or 0) > 0),
                              key=lambda row: (row.occurred_at, row.event_id)):
            take = min(available, int(payment.unrecovered_micro or 0))
            payment.recovered_micro = int(payment.recovered_micro or 0) + take
            payment.unrecovered_micro = int(payment.unrecovered_micro or 0) - take
            payment.debit_status = "debited" if payment.unrecovered_micro == 0 else "partial"
            money.total_credits_microdollars -= take
            available -= take
        self._sync_principal_recovery_pause_locked(workspace_id)

    def settle(self, reservation_id: str, actual_microdollars: int) -> None:
        self.api_keys.settle(reservation_id, actual_microdollars)

    def refund(self, reservation_id: str) -> None:
        with self._lock:
            self.api_keys.refund(reservation_id)
            if trust_program_armed(self):
                self._recover_released_credit_locked(self.api_keys.reservations[reservation_id].workspace_id)

    # --- Cross-plane credit transfer ---------------------------------------
    #
    # The InMemory twin of the Postgres implementation. See
    # trusted_router.credit_transfer for the state machine, which plane holds
    # the value in each state, and the conservation invariant. `self._lock` is
    # this backend's transaction: every insert-once check and the balance
    # change it authorizes happen inside ONE acquisition, so a concurrent
    # caller can never observe (or act on) a half-applied transition.

    def open_credit_transfer(
        self,
        *,
        transfer_id: str,
        workspace_id: str,
        amount_microdollars: int,
        destination: str,
    ) -> CreditTransfer:
        """SOURCE side: debit into escrow. Value becomes held by THIS plane."""
        transfer_id = validate_transfer_id(transfer_id)
        amount = validate_amount(amount_microdollars)
        with self._lock:
            existing = self.credit_transfers.get(transfer_id)
            if existing is not None:
                # Redelivered open: return the first one, debit nothing.
                # But only to a caller naming the SAME move — an id is not an
                # agreement. A different destination lets two planes rule on
                # one escrow; a different workspace or amount reports somebody
                # else's completed transfer as this caller's.
                credit_transfer.require_matching_transfer(
                    transfer_id,
                    existing,
                    workspace_id=workspace_id,
                    amount_microdollars=amount,
                    destination=destination,
                )
                return existing
            money = self.credit_money.get(workspace_id)
            available = (
                0
                if money is None
                else money.total_credits_microdollars
                - money.total_usage_microdollars
                - money.reserved_microdollars
            )
            if money is None or amount > available:
                # Nothing was written yet, so the transfer id stays usable
                # after a top-up — a refused transfer leaves no trace.
                raise ValueError("insufficient credits")
            money.total_credits_microdollars -= amount
            transfer = CreditTransfer(
                id=transfer_id,
                workspace_id=workspace_id,
                amount_microdollars=amount,
                destination=str(destination or ""),
                state=credit_transfer.ESCROWED,
            )
            self.credit_transfers[transfer_id] = transfer
            return transfer

    def get_credit_transfer(self, transfer_id: str) -> CreditTransfer | None:
        with self._lock:
            return self.credit_transfers.get(transfer_id)

    def list_open_credit_transfers(
        self, limit: int = 100, *, after_id: str = ""
    ) -> list[CreditTransfer]:
        """Transfers still in ESCROWED — the recovery queue, paged by id."""
        bounded = max(1, min(int(limit), 500))
        cursor_id = str(after_id or "")
        with self._lock:
            return [
                transfer
                for transfer in sorted(self.credit_transfers.values(), key=lambda t: t.id)
                if transfer.state == credit_transfer.ESCROWED and transfer.id > cursor_id
            ][:bounded]

    def resolve_credit_transfer(self, *, transfer_id: str, outcome: str) -> CreditTransfer:
        """SOURCE side: record the DESTINATION's verdict, and only that."""
        transfer_id = validate_transfer_id(transfer_id)
        outcome = validate_outcome(outcome)
        target_state = credit_transfer.STATE_FOR_OUTCOME[outcome]
        with self._lock:
            existing = self.credit_transfers.get(transfer_id)
            if existing is None:
                raise KeyError(transfer_id)
            if existing.state != credit_transfer.ESCROWED:
                if existing.state != target_state:
                    raise CreditTransferConflict(
                        f"transfer {transfer_id} is {existing.state}; "
                        f"cannot re-resolve it as {target_state}"
                    )
                return existing
            # Look the balance up BEFORE recording the state. The Postgres twin
            # gets this for free — a rowcount != 1 rolls the whole transaction
            # back — but a dict store has no rollback, so writing the state
            # first and then raising leaves the transfer RETURNED with nothing
            # returned. That is value destroyed in the store the conservation
            # tests assert against, i.e. a place a real bug could hide.
            money = (
                self.credit_money.get(existing.workspace_id)
                if outcome == credit_transfer.REJECTED
                else None
            )
            if outcome == credit_transfer.REJECTED and money is None:
                raise RuntimeError(f"missing credit money for workspace {existing.workspace_id}")
            resolved = dataclasses.replace(existing, state=target_state, resolved_at=iso_now())
            self.credit_transfers[transfer_id] = resolved
            if money is not None:
                money.total_credits_microdollars += existing.amount_microdollars
            return resolved

    def claim_credit_transfer(
        self,
        *,
        transfer_id: str,
        workspace_id: str,
        amount_microdollars: int,
        source: str,
        accept: bool,
    ) -> str:
        """DESTINATION side: decide a transfer's fate, exactly once."""
        transfer_id = validate_transfer_id(transfer_id)
        amount = validate_amount(amount_microdollars)
        requested = credit_transfer.ACCEPTED if accept else credit_transfer.REJECTED
        with self._lock:
            recorded = self.credit_transfer_claims.get(transfer_id)
            if recorded is not None:
                # First writer won; every later caller learns that verdict —
                # but only a caller asking about the SAME move. The recorded
                # verdict says nothing about a different (workspace, amount),
                # and replaying it hands a second source plane "accepted" for
                # free: it debited, nothing here was credited.
                credit_transfer.require_matching_transfer(
                    transfer_id,
                    recorded,
                    workspace_id=workspace_id,
                    amount_microdollars=amount,
                    source=str(source or ""),
                )
                return str(recorded["outcome"])
            if requested == credit_transfer.ACCEPTED:
                money = self.credit_money.get(workspace_id)
                if money is None:
                    # No workspace here yet: write no claim, so the source can
                    # retry once it is federated rather than being told a
                    # plane accepted value it never credited.
                    raise ValueError(
                        f"no credit balance for workspace {workspace_id} on this plane"
                    )
                money.total_credits_microdollars += amount
                recorded_at = dt.datetime.now(dt.UTC)
                self.trust_events[(workspace_id, transfer_id)] = payment_or_grant_event(
                    workspace_id,
                    transfer_id,
                    amount,
                    CreditProvenance("grant", "system", None, recorded_at),
                    recorded_at=recorded_at,
                )
            self.credit_transfer_claims[transfer_id] = {
                "outcome": requested,
                "workspace_id": workspace_id,
                "amount_microdollars": amount,
                "source": str(source or ""),
                "created_at": iso_now(),
            }
            return requested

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
        from trusted_router.storage_legacy_trust import BillingPausedError
        with self._lock:
            if trust_program_armed(self):
                terminal_key = (workspace_id, key_hash, idempotency_key or "")
                existing = self.api_keys.get_gateway_authorization_by_idempotency_key(workspace_id, key_hash, idempotency_key) if idempotency_key is not None else None
                if existing is not None:
                    return existing
                reservation = self.api_keys.reservations.get(credit_reservation_id) if credit_reservation_id is not None else None
                if reservation is not None and (
                    reservation.workspace_id != workspace_id or reservation.key_hash != key_hash
                ):
                    raise ValueError("credit reservation belongs to another caller")
                stale_epoch = (expected_pause_epoch is not None and expected_pause_epoch != self._legacy_pause_epoch(workspace_id)) or (credit_reservation_id is not None and
                    self._reservation_pause_epochs.get(credit_reservation_id, 0) != self._legacy_pause_epoch(workspace_id))
                if self._legacy_paused(workspace_id) or stale_epoch or terminal_key in self._paused_authorizations:
                    if terminal_key not in self._paused_authorizations or idempotency_key is None:
                        if credit_reservation_id is not None:
                            self.refund(credit_reservation_id)
                        from trusted_router.storage_legacy_trust import legacy_key_hold

                        hold = (
                            legacy_key_hold(self.api_keys.get_by_hash(key_hash), estimated_microdollars, usage_type)
                            if key_reserved_microdollars is None else max(0, int(key_reserved_microdollars))
                        )
                        self.api_keys.refund_limit(key_hash, hold, usage_type=usage_type)
                        if idempotency_key is not None:
                            self._paused_authorizations.add(terminal_key)
                    raise BillingPausedError()
            authorization = self.api_keys.create_gateway_authorization(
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
                pricing_snapshot=pricing_snapshot,
                candidate_tariffs=candidate_tariffs,
                stage_d_reason=stage_d_reason,
                settlement=settlement,
                expires_at=expires_at,
                deferred_cap_microdollars=deferred_cap_microdollars,
                invocation_nonce=invocation_nonce,
                gateway_request_id=gateway_request_id,
                created_at=created_at,
            )
            if model_id == DESIGN_MODEL and not authorization.settled:
                self.design_jobs.reserve(authorization)
            return authorization

    def get_gateway_authorization(self, authorization_id: str) -> GatewayAuthorization | None:
        return self.api_keys.get_gateway_authorization(authorization_id)

    def get_gateway_authorization_by_gateway_request_id(
        self, gateway_request_id: str
    ) -> GatewayAuthorization | None:
        with self._lock:
            matches = (
                authorization
                for authorization in self.api_keys.gateway_authorizations.values()
                if authorization.gateway_request_id == gateway_request_id
            )
            first = next(matches, None)
            if next(matches, None) is not None:
                raise AmbiguousGatewayRequestId(
                    "multiple authorizations share the gateway request id"
                )
            return first

    def get_gateway_authorization_by_idempotency_key(
        self, workspace_id: str, key_hash: str, idempotency_key: str
    ) -> GatewayAuthorization | None:
        if trust_program_armed(self) and (workspace_id, key_hash, idempotency_key) in self._paused_authorizations:
            from trusted_router.storage_legacy_trust import BillingPausedError
            raise BillingPausedError()
        return self.api_keys.get_gateway_authorization_by_idempotency_key(
            workspace_id, key_hash, idempotency_key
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
        """Atomically finalize gateway billing + usage in the in-memory backend.

        This mirrors the production Spanner transaction: release the credit
        reservation, release key-limit holds, write generation metadata, add
        key usage, and mark the gateway authorization settled under one lock.
        """
        actual_usage_type = UsageType.coerce(selected_usage_type)
        with self._lock:
            authorization = self.api_keys.gateway_authorizations.get(authorization_id)
            if authorization is None or authorization.settled:
                return False

            external = authorization.rampart_external_usage(success, actual_usage_type, generation)
            if authorization.credit_reservation_id is not None:
                if success and (actual_usage_type == UsageType.CREDITS or external is not None):
                    self.api_keys.settle(authorization.credit_reservation_id, actual_microdollars)
                else:
                    self.api_keys.refund(authorization.credit_reservation_id)

            key_reserved_microdollars = authorization.frozen_key_hold_microdollars()
            if success:
                self.api_keys.settle_limit(
                    authorization.key_hash,
                    key_reserved_microdollars,
                    actual_microdollars,
                    usage_type=authorization.usage_type,
                )
                if generation is not None:
                    self.generation_store.add(generation)
            else:
                self.api_keys.refund_limit(
                    authorization.key_hash,
                    key_reserved_microdollars,
                    usage_type=authorization.usage_type,
                )

            authorization.record_finalization(
                success=success,
                actual_microdollars=actual_microdollars,
                selected_usage_type=actual_usage_type,
                generation=generation,
            )
            return True

    # Generations + activity + benchmarks delegate to storage_generations.
    def add_generation(self, generation: Generation) -> None:
        self.generation_store.add(generation)

    def record_prepaid_generation(self, generation: Generation) -> bool:
        return self.generation_store.record_prepaid(generation)

    def record_client_events_batch(self, payload: dict[str, Any]) -> None:
        event_id = f"{payload['tenant_id']}:{payload['batch_id']}"
        with self._lock:
            if event_id in self.client_event_ids:
                return
            self.client_event_ids.add(event_id)
            self.client_events_batches.append(dict(payload))
            if len(self.client_events_batches) > 1_000:
                removed = self.client_events_batches.pop(0)
                self.client_event_ids.discard(f"{removed['tenant_id']}:{removed['batch_id']}")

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
        return self.generation_store.benchmark_samples(
            date=date, provider=provider, model=model, limit=limit
        )

    def provider_route_benchmark_samples(
        self,
        *,
        cutoff: str,
        per_route_limit: int,
        limit: int,
    ) -> list[ProviderBenchmarkSample]:
        return self.generation_store.route_benchmark_samples(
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
        return self.generation_store.account_refusal_samples(
            cutoff=cutoff, per_route_limit=per_route_limit, limit=limit,
        )

    def record_synthetic_probe_sample(self, sample: SyntheticProbeSample) -> None:
        self.synthetic_store.record(sample)

    def operational_analytics_outbox_freshness(self) -> OutboxFreshness:
        """No outbox exists in memory, and this says so rather than returning 0.

        The in-memory backend never enqueues an operational-analytics row and
        has no drain behind it, so an empty queue here is not evidence that a
        drain is keeping up -- it is evidence that there is nothing to keep up
        with. Reporting `not_configured` keeps a dev or test deployment from
        publishing the healthiest possible number for a pipeline it does not
        run.
        """
        return OutboxFreshness.unavailable(BACKEND_MEMORY, REASON_NOT_CONFIGURED)

    def synthetic_probe_samples(
        self,
        *,
        date: str | None = None,
        target: str | None = None,
        probe_type: str | None = None,
        monitor_region: str | None = None,
        limit: int = 1000,
    ) -> list[SyntheticProbeSample]:
        return self.synthetic_store.query(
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
        return self.synthetic_store.query_rollups(
            period=period,
            since=since,
            until=until,
            include_histograms=include_histograms,
            limit=limit,
        )

    def get_generation(self, generation_id: str) -> Generation | None:
        return self.generation_store.get(generation_id)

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
        return self.generation_store.activity(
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
        return self.generation_store.activity_events(
            workspace_id,
            api_key_hash=api_key_hash,
            date=date,
            limit=limit,
            tag_key=tag_key,
            tag_value=tag_value,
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
        return self.generation_store.activity_result(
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
        return self.generation_store.activity_events_result(
            workspace_id,
            api_key_hash=api_key_hash,
            date=date,
            limit=limit,
            tag_key=tag_key,
            tag_value=tag_value,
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
        return self.generation_store.activity_tag_summary(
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
        return self.generation_store.activity_tag_events(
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
        return self.generation_store.usage_series(
            workspace_id,
            window_minutes=window_minutes,
            granularity=granularity,
            api_key_hash=api_key_hash,
            by_model=by_model,
        )

    def reconcile_generation_activity(
        self,
        workspace_id: str,
        *,
        date: str | None = None,
        limit: int = 1000,
    ) -> int:
        return self.generation_store.reconcile_activity(
            workspace_id,
            date=date,
            limit=limit,
        )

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
        with self._lock:
            if validated_id not in self.pool_book_marks:
                return None
            body = self.pool_book_marks[validated_id]
        return parse_pool_book_mark(body)

    def put_pool_book_mark(self, book_id: str, mark: int) -> None:
        validated_id = check_pool_book_id(book_id)
        body = pool_book_mark_body(mark)
        with self._lock:
            self.pool_book_marks[validated_id] = body

    def get_pool_rounds_paused(self) -> bool:
        with self._lock:
            if POOL_ROUNDS_PAUSE_ID not in self.pool_rounds_pause:
                return False
            body = self.pool_rounds_pause[POOL_ROUNDS_PAUSE_ID]
        return parse_pool_rounds_pause(body)

    def put_pool_rounds_paused(self, paused: bool) -> None:
        body = pool_rounds_pause_body(paused)
        with self._lock:
            self.pool_rounds_pause[POOL_ROUNDS_PAUSE_ID] = body

    # ── Wallet challenges + verification tokens ────────────────────────
    # These delegate to composed feature stores. See
    # storage_wallet_challenges.py and storage_verification_tokens.py.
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

    # OAuth authorization codes delegate to storage_oauth_codes.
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
        with self._lock:
            self.consent_requests[consent.id] = consent
            return consent

    def get_consent_request(self, consent_id: str) -> ConsentRequest | None:
        with self._lock:
            return self.consent_requests.get(consent_id)

    def consume_consent_request(
        self, consent_id: str, *, user_id: str, workspace_id: str, csrf_token: str
    ) -> ConsentRequest | None:
        with self._lock:
            consent = self.consent_requests.get(consent_id)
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
            return consent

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

    # ── Email send blocks (SES bounce/complaint suppression) ────────────
    # Delegates to the composed InMemoryEmailBlocks store; see
    # storage_email_blocks.py for the data + logic.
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
        with self._lock:
            claim = self.starter_sessions.get(session_key)
            holder = starter_session_holder(claim, workspace_id, now=now, window_seconds=window_seconds)
            if record and holder is None and starter_session_needs_write(claim, workspace_id, now=now, window_seconds=window_seconds):
                self.starter_sessions[session_key] = {"workspace_id": workspace_id, "at": now}
            return holder

    def claim_retirement_notices(
        self, workspace_id: str, retirement_ids: list[str], *, occurred_at: str,
    ) -> list[str]:
        with self._lock:
            notices = self.retirement_notices.setdefault(workspace_id, {})
            claimed = sorted(set(retirement_ids) - notices.keys())
            notices.update(dict.fromkeys(claimed, occurred_at))
            return claimed

    def reserved_resale_position_page(self, *, cursor: str | None = None, limit: int = 100) -> dict[str, Any]:
        if not 1 <= limit <= 100:
            raise ValueError("Invalid reservation page size")
        with self._lock:
            ids = sorted(key for kind, key in self.resale_entities if kind == "nyte_position" and key > (cursor or ""))[:limit + 1]
            return {"ids": ids[:limit], "cursor": ids[limit - 1] if len(ids) > limit else None}

    def reserved_resale(self, command: dict[str, Any]) -> dict[str, Any]:
        from trusted_router.storage_resale import execute

        with self._lock:
            def read(kind: str, key: str) -> dict[str, Any]:
                if kind == "reserved_notification":
                    return self.reserved_notifications.get(key, {})
                return self.resale_entities.get((kind, key), {})

            return execute(read, lambda kind, key, row: self.resale_entities.__setitem__((kind, key), row), command)

    def claim_reserved_notification(self, session_id: str, owner: str, *, now: int) -> tuple[str, int]:
        """Atomically claim delivery and preserve the first paid-webhook timestamp."""
        with self._lock:
            row = self.reserved_notifications.get(session_id, {})
            purchase_completed_at = int(row.get("purchase_completed_at", now))
            if row.get("sent"):
                return "sent", purchase_completed_at
            if row.get("lease_until", 0) > now:
                return "busy", purchase_completed_at
            self.reserved_notifications[session_id] = {
                "owner": owner, "lease_until": now + 120, "sent": False,
                "purchase_completed_at": purchase_completed_at,
            }
            return "claimed", purchase_completed_at

    def finish_reserved_notification(self, session_id: str, owner: str, *, sent: bool) -> None:
        with self._lock:
            row = self.reserved_notifications.get(session_id, {})
            if row.get("owner") == owner:
                row.update(sent=sent, lease_until=0)

    def managed_key_promoted(self, provider: str, generation: str) -> bool:
        with self._lock:
            return (provider, generation) in self.managed_key_promotions

    def record_managed_key_promotion(self, provider: str, generation: str) -> None:
        with self._lock:
            self.managed_key_promotions.add((provider, generation))

    def record_webhook_event_once(self, source: str, event_id: str) -> bool:
        with self._lock:
            key = (source, event_id)
            if key in self.webhook_events:
                return False
            self.webhook_events.add(key)
            return True

    def webhook_event_recorded(self, source: str, event_id: str) -> bool:
        with self._lock:
            return (source, event_id) in self.webhook_events


#: Analytics mirror. No-op until the app factory installs a real one, so
#: importing this module never starts a background thread (tests, CLIs).
_ANALYTICS_SINK: AnalyticsSink = NullAnalyticsSink()


class _StoreProxy:
    """Singleton that forwards method calls to the active backend.

    Tests build an `InMemoryStore` and call `configure_store(...)`;
    production builds a `SpannerStore` from the same call site.
    Both are siblings under the `Store` Protocol — there's no runtime
    inheritance, so a method missing from `SpannerStore` is a
    static-typing error at the call site (where `STORE: Store` is
    consulted) rather than a silent in-process fallback.

    The proxy exposes `target` as `InMemoryStore` for the test suite,
    which inspects the backend's instance dicts directly. Production
    code routes through `STORE: Store` (the Protocol) and never reaches
    those attributes.
    """

    def __init__(self, initial: Store | None = None) -> None:
        self._lock = threading.RLock()
        self._target: Store = initial or InMemoryStore()

    def _configure(self, target: Store) -> None:
        with self._lock:
            self._target = target

    @property
    def target(self) -> Store:
        with self._lock:
            return self._target

    @property
    def in_memory_target(self) -> InMemoryStore:
        """Tests inspect backend dicts directly — they only run against
        InMemoryStore. Use this in tests instead of casting STORE."""
        target = self.target
        if not isinstance(target, InMemoryStore):
            raise TypeError("in_memory_target is only valid for the InMemoryStore backend")
        return target

    def record_provider_benchmark(self, sample: Any) -> None:
        """Write to the authoritative store, then mirror to analytics.

        Defined explicitly rather than falling through `__getattr__` because
        this is the single chokepoint every caller already routes through, so
        the fan-out cannot miss a call site. It is deliberately NOT a wrapper
        object around the store: `typed_billing_store()` unwraps this proxy to
        do its capability check, and an extra layer it did not know about
        would make that check read False and silently route typed billing down
        the legacy path.

        The store write is authoritative and its exceptions propagate. The
        analytics mirror is best-effort and, by the sink's contract, cannot
        raise.
        """
        self.target.record_provider_benchmark(sample)
        _ANALYTICS_SINK.record_benchmark_sample(sample)

    def __getattr__(self, name: str) -> Any:
        return getattr(self.target, name)


from trusted_router.store_protocol import (  # noqa: E402 - forward dep on Store protocols.
    ShadowStore,
    Store,
    TypedBillingStore,
)

_STORE_PROXY = _StoreProxy()
STORE: Store = cast(Store, _STORE_PROXY)


def configure_store(target: Store) -> None:
    _STORE_PROXY._configure(target)


def typed_billing_store(store: Any = None) -> TypedBillingStore | None:
    """The live store (or the given `store`) as a TypedBillingStore, or None
    when the backend lacks the typed-Spanner capability.

    MUST be used instead of ``isinstance(STORE, TypedBillingStore)``: the module
    STORE is a ``_StoreProxy`` and ``isinstance`` against a runtime_checkable
    Protocol does NOT see methods that are only reachable through the proxy's
    ``__getattr__`` — so the guard would read False even for a typed Spanner
    backend and silently route every typed authorize/settle down the legacy
    path (codex #97). Unwrap the proxy to its real target and check that."""
    target = _STORE_PROXY.target if store is None else store
    if isinstance(target, _StoreProxy):
        target = target.target
    return target if isinstance(target, TypedBillingStore) else None


def configure_analytics_sink(sink: AnalyticsSink) -> None:
    """Install the analytics mirror. Called once from the app factory."""
    global _ANALYTICS_SINK
    _ANALYTICS_SINK = sink


def create_store(settings: Any, *, initialize_schema: bool = True) -> Store:
    backend = str(getattr(settings, "storage_backend", "memory")).lower()
    if backend == "memory":
        return InMemoryStore(
            trust_settings=settings,
            max_workspaces_per_owner=int(
                getattr(settings, "max_workspaces_per_owner", 25)
            ),
            trust_qualifying_providers=frozenset(
                getattr(settings, "trust_qualifying_provider_set", {"stripe", "x402"})
            ),
            trust_tier3_min_days=int(getattr(settings, "trust_tier3_min_days", 30)),
            trust_tier3_min_paid_microdollars=int(
                getattr(settings, "trust_tier3_min_paid_microdollars", 50_000_000)
            ),
        )
    if backend == "postgres":
        # Postgres-wire system of record for the non-GCP deployments. The same
        # implementation runs on Azure Flexible Server / Citus, AWS Aurora DSQL,
        # and Spanner's PostgreSQL dialect, which is why there is one backend
        # here and not three.
        from trusted_router.storage_postgres import PostgresStore

        dsn = str(getattr(settings, "postgres_dsn", "") or "")
        if not dsn:
            raise ValueError(
                "TR_STORAGE_BACKEND=postgres requires TR_POSTGRES_DSN. "
                "Without it the process would start and fail on first query."
            )
        store = PostgresStore(
            dsn,
            trust_settings=settings,
            postgres_iam_auth=str(getattr(settings, "postgres_iam_auth", "") or ""),
            postgres_iam_region=str(getattr(settings, "postgres_iam_region", "") or ""),
            operational_analytics_outbox_enabled=bool(
                getattr(settings, "operational_analytics_outbox_enabled", False)
            ),
            record_read_backend=getattr(settings, "record_read_backend", "postgres"),
            operational_analytics_clickhouse_url=getattr(
                settings, "operational_analytics_clickhouse_url", ""
            ),
            operational_analytics_clickhouse_user=getattr(
                settings, "operational_analytics_clickhouse_user", "tr_control_read"
            ),
            operational_analytics_clickhouse_password=getattr(
                settings, "operational_analytics_clickhouse_password", ""
            ),
            operational_analytics_clickhouse_database=getattr(
                settings, "operational_analytics_clickhouse_database", "tr"
            ),
            max_workspaces_per_owner=int(
                getattr(settings, "max_workspaces_per_owner", 25)
            ),
            trust_qualifying_providers=frozenset(
                getattr(settings, "trust_qualifying_provider_set", {"stripe", "x402"})
            ),
            trust_tier3_min_days=int(getattr(settings, "trust_tier3_min_days", 30)),
            trust_tier3_min_paid_microdollars=int(
                getattr(settings, "trust_tier3_min_paid_microdollars", 50_000_000)
            ),
        )
        if initialize_schema:
            store.apply_schema()
        return store
    if backend == "spanner-clickhouse":
        from trusted_router.storage_gcp import SpannerStore

        return SpannerStore(
            trust_settings=settings,
            project_id=settings.gcp_project_id,
            spanner_instance_id=settings.spanner_instance_id,
            spanner_database_id=settings.spanner_database_id,
            generation_records_enabled=getattr(
                settings,
                "generation_records_enabled",
                False,
            ),
            request_record_write_mode=getattr(settings, "request_record_write_mode", "legacy"),
            analytics_outbox_enabled=getattr(settings, "analytics_outbox_enabled", False),
            operational_analytics_outbox_enabled=getattr(
                settings,
                "operational_analytics_outbox_enabled",
                False,
            ),
            operational_analytics_sink=getattr(settings, "operational_analytics_sink", "outbox"),
            operational_analytics_clickhouse_write_user=getattr(
                settings, "operational_analytics_clickhouse_write_user", "tr"
            ),
            operational_analytics_clickhouse_write_password=getattr(
                settings, "operational_analytics_clickhouse_write_password", ""
            ),
            operational_analytics_clickhouse_url=getattr(
                settings, "operational_analytics_clickhouse_url", ""
            ),
            operational_analytics_clickhouse_user=getattr(
                settings,
                "operational_analytics_clickhouse_user",
                "tr_control_read",
            ),
            operational_analytics_clickhouse_password=getattr(
                settings, "operational_analytics_clickhouse_password", ""
            ),
            operational_analytics_clickhouse_database=getattr(
                settings, "operational_analytics_clickhouse_database", "tr"
            ),
            max_workspaces_per_owner=int(
                getattr(settings, "max_workspaces_per_owner", 25)
            ),
            trust_qualifying_providers=frozenset(
                getattr(settings, "trust_qualifying_provider_set", {"stripe", "x402"})
            ),
            trust_tier3_min_days=int(getattr(settings, "trust_tier3_min_days", 30)),
            trust_tier3_min_paid_microdollars=int(
                getattr(settings, "trust_tier3_min_paid_microdollars", 50_000_000)
            ),
        )
    raise ValueError(f"unsupported storage backend: {backend}")


def _clone_topup_failure_notice(notice: TopupFailureNotice) -> TopupFailureNotice:
    return dataclasses.replace(
        notice,
        expired_payment_intent_ids=list(notice.expired_payment_intent_ids),
        emailed_payment_intent_ids=list(notice.emailed_payment_intent_ids),
        emailed_payment_intent_tokens=dict(notice.emailed_payment_intent_tokens),
    )


def _parse_iso_timestamp(value: str) -> dt.datetime:
    parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.UTC)
    return parsed.astimezone(dt.UTC)


def _normalize_email(value: str) -> str:
    normalized = value.strip().lower()
    if "@" not in normalized:
        normalized = f"{normalized}@trustedrouter.local"
    return normalized


def speculation_shadow_store(settings: Any) -> ShadowStore | None:
    """Optional native adapter; no schema or issuer access when disabled."""
    if not settings.speculative_provider_shadow_enabled or settings.speculation_shadow_plane != "gcp":
        return None
    from trusted_router.storage_gcp import SpannerStore
    from trusted_router.storage_gcp_speculation_shadow import SpannerSpeculationShadow
    target = _STORE_PROXY.target
    return SpannerSpeculationShadow(target, settings) if isinstance(target, SpannerStore) else None
