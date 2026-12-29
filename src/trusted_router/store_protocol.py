"""Static contract for the storage backend.

`Store` enumerates every public method that route code, services, or auth
relies on. `InMemoryStore` and `SpannerStore` both implement it,
which lets mypy verify that route code only touches the declared surface
and that the two backends stay signature-compatible — a missing or
drifted method on either implementation becomes a static-typing error
instead of a 4-AM AttributeError.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from typing import Any, Literal, Protocol, runtime_checkable

from trusted_router.design_jobs import DesignJobs
from trusted_router.gateway_boot import GatewayBoot
from trusted_router.operational_analytics_freshness import OutboxFreshness
from trusted_router.spend_windows import KeyLimitReserveResult
from trusted_router.storage_models import (
    AcquisitionAttribution,
    ActivationReminderTask,
    AdverseTrustEvent,
    AdverseTrustResult,
    ApiKey,
    ApiKeyAuthContext,
    ApiKeyUsageSnapshot,
    AppMarkupPayout,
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
    CustomModelMarkupPayout,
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
    TopupFailureNotice,
    TrustEvent,
    TrustInboxRow,
    TrustOverride,
    User,
    UserModelPayout,
    UserProvidedModel,
    VerificationToken,
    VideoJob,
    WalletChallenge,
    Workspace,
)
from trusted_router.types import UsageType


@runtime_checkable
class Store(Protocol):
    """Public surface that both InMemoryStore and SpannerStore satisfy."""

    # Lifecycle ---------------------------------------------------------------
    def reset(self) -> None: ...

    def get_company_affiliation_document(self, document_id: str) -> dict[str, Any] | None: ...

    def get_company_affiliation_directory(self) -> Any: ...
    def publish_company_affiliation_documents(
        self, documents: dict[str, dict[str, Any]], *, expected_revision: str | None,
    ) -> None: ...

    #: False on a backend whose key writes are unimplemented. Callers that
    #: mutate keys check this BEFORE writing: discovering the gap by catching
    #: the raise mid-sequence cannot distinguish "nothing was written" from
    #: "a write landed then raised", and guessing wrong either skips a needed
    #: repair or reports a capability gap as data corruption.
    def supports_key_writes(self) -> bool: ...
    def workspace_owner_usernames(self, workspace_ids: list[str]) -> dict[str, str | None]: ...

    def supports_user_credit_transfers(self) -> bool: ...
    def readiness_check(self) -> None: ...

    # Users + workspaces ------------------------------------------------------
    def get_social_reward_enrollment(self, user_id: str) -> SocialRewardEnrollment | None: ...
    def dismiss_social_rewards(self, user_id: str) -> bool: ...
    def mark_social_reward_first_call(self, user_id: str) -> bool: ...
    def has_credit_grant(self, workspace_id: str, event_id: str) -> bool: ...

    def ensure_user(
        self,
        user_id: str,
        email: str | None = ...,
        *,
        trial_credit_microdollars: int | None = ...,
        email_verified: bool = ...,
        social_rewards_issuer: str | None = ...,
        credit_domain_limit: int | None = ...,
    ) -> User: ...
    def find_user_by_email(self, email: str) -> User | None: ...
    def find_user_by_wallet(self, address: str) -> User | None: ...
    def find_user_by_username(
        self, username: str, *, fallback_user_id: str = ""
    ) -> User | None:
        """Read index then user for valid names; never return the miss fallback.

        Transfers must supply a real sender ID to match user-row read work.
        """
        ...
    def create_wallet_user(self, address: str) -> User: ...
    def claim_user_username(self, user_id: str, username: str) -> User: ...
    def set_user_email(self, user_id: str, email: str) -> User | None: ...
    def mark_user_email_verified(self, user_id: str) -> User | None: ...
    def attach_verified_email(self, user_id: str, email: str) -> str:
        """Attach `email` to the user AND mark it verified in one transaction.

        Returns an EMAIL_ATTACH_* outcome. Refuses (writes nothing) when another
        user owns the address, or when the user already has a different
        verified email; re-attaching the same verified address is a no-op
        success. Never transfers an address between users.
        """
        ...
    def close_user_account(self, user_id: str) -> User | None: ...
    def set_user_blocked(
        self, user_id: str, *, blocked: bool, operator_identity: str, reason: str
    ) -> bool:
        """Block a person's access or restore it, with an audit record.

        Returns False if it already stood so. Raises ValueError
        ``user_not_found`` or ``account_closed``, or for a blank operator or
        reason. Sessions from before the block work again once it is lifted.
        """
        ...
    def set_user_identity_status(
        self,
        user_id: str,
        *,
        status: str,
        session_id: str | None = ...,
        session_url: str | None = ...,
        decision_code: int | None = ...,
        decision_reason: str | None = ...,
        decision_reason_code: int | None = ...,
        verified_name: str | None = ...,
        increment_attempts: bool = ...,
    ) -> User | None: ...
    def apply_veriff_identity_decision(
        self,
        user_id: str,
        *,
        event_id: str,
        session_id: str,
        status: str,
        decision_code: int,
        decision_reason: str | None = ...,
        decision_reason_code: int | None = ...,
        verified_name: str | None = ...,
    ) -> str: ...
    # Phone ownership proof for notifications. The rules live in
    # phone_verification.py; a backend only reads the user, applies them, and
    # writes it back, so the three stores cannot drift apart on policy.
    def begin_phone_verification(
        self, user_id: str, phone: str, channel: str | None = ...
    ) -> tuple[str, User] | None: ...
    def confirm_phone_verification(self, user_id: str, code: str) -> tuple[str, User | None]: ...
    def cancel_phone_verification(self, user_id: str) -> User | None: ...
    def set_user_phone_last_refused(self, user_id: str, phone: str) -> User | None: ...
    def set_user_github_identity(
        self, user_id: str, login: str, account_created_at: str | None
    ) -> User | None: ...
    def set_user_paypal_payer_match(self, user_id: str, matches: bool) -> User | None: ...
    def clear_user_phone(self, user_id: str) -> User | None: ...
    def get_user(self, user_id: str) -> User | None: ...
    def signup(
        self,
        *,
        email: str,
        workspace_name: str | None = ...,
        trial_credit_microdollars: int = ...,
        email_verified: bool = ...,
        social_rewards_issuer: str | None = ...,
        credit_domain_limit: int | None = ...,
    ) -> SignupResult | None: ...
    def create_acquisition_attribution(self, record: AcquisitionAttribution) -> bool: ...
    def get_acquisition_attribution(self, workspace_id: str) -> AcquisitionAttribution | None: ...
    def claim_acquisition_milestones(
        self,
        workspace_id: str,
        milestones: list[str],
        *,
        occurred_at: str,
    ) -> tuple[AcquisitionAttribution | None, list[str]]: ...
    def record_acquisition_purchase(
        self,
        workspace_id: str,
        *,
        amount_microdollars: int,
        occurred_at: str,
    ) -> AcquisitionAttribution | None: ...
    def repair_google_ads_delivery_queue(self, *, since: str, limit: int) -> int: ...
    def purge_expired_google_ads_click_ids(self, *, before: str, limit: int) -> int: ...
    def claim_google_ads_deliveries(
        self,
        *,
        limit: int,
        lease_seconds: int,
    ) -> list[GoogleAdsConversion]: ...
    def mark_google_ads_delivery_submitted(
        self,
        *,
        order_id: str,
        occurred_at: str,
        lease_owner: str,
        request_id: str,
    ) -> GoogleAdsConversion | None: ...
    def mark_google_ads_delivery_failed(
        self,
        *,
        order_id: str,
        occurred_at: str,
        lease_owner: str,
        error: str,
        retryable: bool,
        max_attempts: int,
    ) -> GoogleAdsConversion | None: ...
    def list_activation_reminders(self, *, limit: int = ...) -> list[ActivationReminderTask]: ...
    def delete_activation_reminders(self, reminder_ids: list[str]) -> None: ...
    def claim_activation_reminder(
        self,
        workspace_id: str,
        stage: str,
        *,
        occurred_at: str,
    ) -> tuple[AcquisitionAttribution | None, bool]: ...
    def upsert_bedrock_group_buy_pledge(
        self, pledge: BedrockGroupBuyPledge
    ) -> BedrockGroupBuyPledge: ...
    def get_bedrock_group_buy_pledge(self, user_id: str) -> BedrockGroupBuyPledge | None: ...
    def withdraw_bedrock_group_buy_pledge(self, user_id: str) -> bool: ...
    def bedrock_group_buy_aggregate(self) -> BedrockGroupBuyAggregate: ...
    def list_bedrock_group_buy_public_messages(
        self, *, limit: int = ...
    ) -> list[BedrockGroupBuyPublicMessage]: ...
    def list_bedrock_group_buy_private_pledges(
        self, *, limit: int = ...
    ) -> list[BedrockGroupBuyPledge]: ...
    def create_workspace(
        self,
        owner_user_id: str,
        name: str,
        *,
        trial_credit_microdollars: int | None = ...,
    ) -> Workspace: ...
    def list_workspaces_for_user(self, user_id: str) -> list[Workspace]: ...
    def get_workspace(self, workspace_id: str) -> Workspace | None: ...
    def get_workspace_for_owner_check(self, workspace_id: str) -> Workspace | None:
        """Includes soft deletion. Only for identity checks on existing resources."""
        ...
    def update_workspace(
        self,
        workspace_id: str,
        *,
        name: str | None = ...,
        deleted: bool | None = ...,
        billing_paused: bool | None = ...,
        billing_pause_reason: str | None = ...,
        origin_policy: str | None = ...,
    ) -> Workspace | None: ...
    def transfer_workspace_ownership(
        self, workspace_id: str, new_owner_user_id: str
    ) -> Workspace: ...
    def set_workspace_trust_override(
        self,
        workspace_id: str,
        *,
        tier: int,
        identity_bypass: bool,
        operator_identity: str,
        reason: str,
    ) -> TrustOverride: ...
    def record_workspace_abuse_and_demote(
        self,
        workspace_id: str,
        *,
        abuse_ref: str,
        operator_identity: str,
        reason: str,
    ) -> bool: ...
    def clear_workspace_abuse_pause(
        self,
        workspace_id: str,
        *,
        abuse_ref: str,
        operator_identity: str,
        reason: str,
    ) -> bool: ...
    def backfill_owner_inventory(
        self, *, source_version: str, environment: str
    ) -> int: ...
    def process_trust_demotion_remainders(self, *, limit: int = ...) -> int: ...
    def add_members(
        self, workspace_id: str, emails: list[str], role: str = ...
    ) -> list[Member]:
        """Add each email's user to the workspace with ``role``, returning one
        row per email in order (emails naming one user share it). A user who
        already owns or administers it (storage_models.MANAGER_ROLES) keeps
        that row, which is returned as stored, even against an add that runs
        concurrently with the one that made them a manager."""
        ...
    def remove_members(self, workspace_id: str, user_ids: list[str]) -> None:
        """Remove each user from the workspace and freeze their indexed chat
        browser keys there (storage_key_usage.freeze_chat_browser_keys): API
        key auth reads no membership."""
        ...
    def list_members(self, workspace_id: str) -> list[Member]: ...
    def user_can_manage(self, user_id: str, workspace_id: str) -> bool: ...
    def user_is_member(self, user_id: str, workspace_id: str) -> bool: ...
    def grant_provider_access(
        self,
        user_id: str,
        provider: str,
        *,
        role: str = ...,
    ) -> ProviderAccessGrant: ...
    def list_provider_access_for_user(self, user_id: str) -> list[ProviderAccessGrant]: ...
    def list_provider_access_for_provider(self, provider: str) -> list[ProviderAccessGrant]: ...
    def revoke_provider_access(self, user_id: str, provider: str) -> bool: ...

    # Auth sessions -----------------------------------------------------------
    def create_auth_session(
        self,
        *,
        user_id: str,
        provider: str,
        label: str,
        ttl_seconds: int,
        workspace_id: str | None = ...,
        state: str = ...,
    ) -> tuple[str, AuthSession]: ...
    def get_auth_session_by_raw(self, raw_token: str) -> AuthSession | None: ...
    def delete_auth_session_by_raw(self, raw_token: str) -> bool: ...
    def session_auth_context(
        self,
        raw_token: str,
        *,
        requested_workspace_id: str | None = ...,
    ) -> SessionAuthContext | None: ...
    def upgrade_auth_session(self, raw_token: str, *, state: str) -> AuthSession | None: ...
    def set_auth_session_workspace(
        self, raw_token: str, workspace_id: str
    ) -> AuthSession | None: ...

    # Wallet challenges (SIWE) ------------------------------------------------
    def create_wallet_challenge(
        self,
        *,
        address: str,
        message: str,
        ttl_seconds: int,
        raw_nonce: str | None = ...,
    ) -> tuple[str, WalletChallenge]: ...
    def consume_wallet_challenge(
        self, raw_nonce: str, *, accepts: Callable[[WalletChallenge], bool] | None = None,
    ) -> WalletChallenge | None: ...

    # Email verification tokens -----------------------------------------------
    def create_verification_token(
        self,
        *,
        user_id: str,
        purpose: str,
        ttl_seconds: int,
    ) -> tuple[str, VerificationToken]: ...
    def consume_verification_token(
        self, raw_token: str, *, purpose: str
    ) -> VerificationToken | None: ...
    def create_oauth_authorization_code(
        self,
        *,
        workspace_id: str,
        user_id: str | None,
        callback_url: str,
        key_label: str,
        ttl_seconds: int,
        app_id: int,
        limit_microdollars: int | None = ...,
        limit_reset: str | None = ...,
        expires_at: str | None = ...,
        code_challenge: str | None = ...,
        code_challenge_method: str | None = ...,
        spawn_agent: str | None = ...,
        spawn_cloud: str | None = ...,
        client_app_id: str = ...,
        scopes: list[str] | None = ...,
        raw_code: str | None = ...,
    ) -> tuple[str, OAuthAuthorizationCode]: ...
    def consume_oauth_authorization_code(self, raw_code: str) -> OAuthAuthorizationCode | None: ...
    def create_consent_request(self, consent: ConsentRequest) -> ConsentRequest: ...
    def get_consent_request(self, consent_id: str) -> ConsentRequest | None: ...
    def consume_consent_request(
        self, consent_id: str, *, user_id: str, workspace_id: str, csrf_token: str
    ) -> ConsentRequest | None: ...

    # Registered OAuth applications -----------------------------------------
    def create_oauth_app(self, app: OAuthApp) -> OAuthApp: ...
    def get_oauth_app(self, app_id: str) -> OAuthApp | None: ...
    def list_oauth_apps_for_user(self, owner_user_id: str) -> list[OAuthApp]: ...
    def update_oauth_app(
        self,
        app_id: str,
        *,
        patch: dict[str, Any],
    ) -> OAuthApp | None: ...

    # Email send blocks (SES bounce/complaint suppression) -------------------
    def block_email_sending(
        self,
        *,
        email: str,
        reason: str,
        bounce_type: str | None = ...,
        feedback_id: str | None = ...,
        mail_class: str | None = ...,
        sender_profile: str | None = ...,
        acquisition_source: str | None = ...,
        acquisition_medium: str | None = ...,
        acquisition_campaign: str | None = ...,
    ) -> EmailSendBlock: ...
    def is_email_blocked(self, email: str) -> bool: ...
    def get_email_block(self, email: str) -> EmailSendBlock | None: ...
    def record_sns_message_once(self, message_id: str) -> bool: ...
    # Returns (lease status, first recorded purchase Unix timestamp).
    def reserved_resale(self, command: dict[str, Any]) -> dict[str, Any]: ...
    def reserved_resale_position_page(self, *, cursor: str | None = None, limit: int = 100) -> dict[str, Any]: ...

    def claim_reserved_notification(self, session_id: str, owner: str, *, now: int) -> tuple[str, int]: ...
    def finish_reserved_notification(self, session_id: str, owner: str, *, sent: bool) -> None: ...
    def record_webhook_event_once(self, source: str, event_id: str) -> bool: ...
    def webhook_event_recorded(self, source: str, event_id: str) -> bool:
        """Whether ``record_webhook_event_once`` already claimed this; claims nothing."""
        ...
    def managed_key_promoted(self, provider: str, generation: str) -> bool: ...
    def record_managed_key_promotion(self, provider: str, generation: str) -> None: ...
    def claim_retirement_notices(
        self, workspace_id: str, retirement_ids: list[str], *, occurred_at: str,
    ) -> list[str]:
        """Atomically record and return unclaimed ids, once per workspace ever.

        The whole batch is claimed before email delivery. Claims never expire,
        including when delivery fails, and contain no recipient addresses.
        """
        ...

    def claim_starter_session(
        self, session_key: str, workspace_id: str, *, now: int, window_seconds: int, record: bool = True,
    ) -> str | None:
        """Claim a client session for one never-funded workspace.

        ``session_key`` is a digest of the client session id, never the raw id.
        Returns the other workspace id when a different workspace claimed the
        session within ``window_seconds``; that claim is left untouched.
        Otherwise records (or keeps) this workspace's claim and returns None.
        With ``record=False`` nothing is written: the same answer, read only.
        """
        ...

    # API keys ----------------------------------------------------------------
    def create_api_key(
        self,
        *,
        workspace_id: str,
        name: str,
        creator_user_id: str | None,
        management: bool = ...,
        raw_key: str | None = ...,
        limit_microdollars: int | None = ...,
        limit_reset: str | None = ...,
        include_byok_in_limit: bool = ...,
        expires_at: str | None = ...,
        limit_daily_microdollars: int | None = ...,
        limit_weekly_microdollars: int | None = ...,
        limit_monthly_microdollars: int | None = ...,
        budget_alert_only: bool = ...,
        budget_strict: bool = ...,
        python_admission_only: bool = ...,
        tags: dict[str, str] | None = ...,
        scopes: list[str] | None = ...,
        app_id: str = ...,
    ) -> tuple[str, ApiKey]: ...
    def get_key_by_hash(self, key_hash: str) -> ApiKey | None: ...
    def typed_key_usage(
        self,
        key_hash: str,
        *,
        allow_stale: bool = ...,
    ) -> dict[str, Any] | None:
        """The key's usage in all and in each of its windows, with the starts of
        the windows that it was summed for: no clock read later tells those."""
        ...
    def get_key_by_lookup_hash(self, lookup_hash: str) -> ApiKey | None: ...

    def upsert_federated_api_key(self, record: dict[str, Any]) -> ApiKey:
        """Persist an identity-only key record resolved from a home plane.

        No secret material, no credits: a federated key seeds at ZERO
        local balance. Copying a balance would mint money.

        Materializes the SHADOW workspace atomically with the key — a key
        whose workspace is missing 403s on every request, so the two must
        never exist apart.
        """
        ...

    # Cross-plane credit transfer ---------------------------------------------
    # The state machine, which plane holds the value in each state, and the
    # conservation invariant live in `trusted_router.credit_transfer`. A store
    # may act as SOURCE (open/resolve) and DESTINATION (claim) at once.
    def open_credit_transfer(
        self,
        *,
        transfer_id: str,
        workspace_id: str,
        amount_microdollars: int,
        destination: str,
    ) -> CreditTransfer:
        """SOURCE: conditionally debit into escrow, idempotent on transfer_id.

        Raises ValueError("insufficient credits") rather than overdrawing.
        """
        ...

    def get_credit_transfer(self, transfer_id: str) -> CreditTransfer | None: ...
    def list_open_credit_transfers(
        self, limit: int = ..., *, after_id: str = ...
    ) -> list[CreditTransfer]:
        """SOURCE: the recovery queue, in id order, starting after `after_id`.

        Paged rather than "the first N", because a transfer the recovery pass
        must SKIP (one escrowed for a different destination) never leaves the
        queue. Without a cursor, enough such rows sorting ahead of the live
        ones would hide every later escrow from recovery forever.
        """
        ...

    def resolve_credit_transfer(self, *, transfer_id: str, outcome: str) -> CreditTransfer:
        """SOURCE: record the destination's verdict; never invent one.

        Repeating the same verdict is a no-op; a disagreeing one raises
        CreditTransferConflict instead of moving value a second time.
        """
        ...

    def claim_credit_transfer(
        self,
        *,
        transfer_id: str,
        workspace_id: str,
        amount_microdollars: int,
        source: str,
        accept: bool,
    ) -> str:
        """DESTINATION: decide once. Returns the DECIDED outcome, which may
        differ from `accept` when another caller got there first."""
        ...

    def get_key_by_raw(self, raw_key: str) -> ApiKey | None: ...
    def api_key_auth_context(self, raw_key: str) -> ApiKeyAuthContext | None: ...
    def list_keys(self, workspace_id: str) -> list[ApiKey]: ...
    def list_api_keys_with_usage(
        self,
        workspace_id: str,
        *,
        limit: int | None = None,
        offset: int = 0,
        include_disabled: bool = True,
    ) -> list[ApiKeyUsageSnapshot]: ...
    def delete_keys(self, workspace_id: str, key_hashes: list[str]) -> dict[str, bool]:
        """Delete only owned keys, in batches of at most 100; deduplicate input."""
        ...
    def record_chat_browser_key(
        self, workspace_id: str, user_id: str, key_hash: str, *, expires_at: str | None = ...,
    ) -> None:
        """Index a chat-browser key under its user and workspace, with its
        expiry so finished rows can be removed without reading the key."""
        ...
    def chat_browser_key_hashes(self, workspace_id: str, user_id: str) -> list[str]:
        """The key hashes indexed for that user in that workspace: one
        key-range read of the index, no key records."""
        ...
    def list_chat_browser_keys(
        self, workspace_id: str, user_id: str, *, key_hashes: list[str] | None = ...,
    ) -> list[ApiKeyUsageSnapshot]:
        """That user's indexed chat-browser keys in that workspace (or just
        ``key_hashes`` of them), disabled ones included, with live usage and
        holds. Reads only that user's index rows and those keys, never the
        rest of the workspace; a damaged usage shard set on one of those keys
        fails closed. Keys that are gone or belong to someone else are
        skipped."""
        ...
    def forget_chat_browser_keys(
        self, workspace_id: str, user_id: str, key_hashes: list[str],
    ) -> None:
        """Remove the index rows of keys that can no longer matter."""
        ...
    def forget_expired_chat_browser_keys(
        self, workspace_id: str, user_id: str, *, expired_before: str,
    ) -> None:
        """Remove that user's index rows whose recorded expiry is at or before
        ``expired_before``, reading only the index rows."""
        ...
    def delete_key(self, key_hash: str) -> bool: ...
    def update_key(self, key_hash: str, patch: dict[str, Any]) -> ApiKey | None: ...
    def reserve_key_limit(
        self,
        key_hash: str,
        amount_microdollars: int,
        *,
        usage_type: UsageType | str,
    ) -> KeyLimitReserveResult: ...
    def settle_key_limit(
        self,
        key_hash: str,
        reserved_microdollars: int,
        actual_microdollars: int,
        *,
        usage_type: UsageType | str,
    ) -> None: ...
    def refund_key_limit(
        self,
        key_hash: str,
        reserved_microdollars: int,
        *,
        usage_type: UsageType | str,
    ) -> None: ...

    # BYOK --------------------------------------------------------------------
    def upsert_byok_provider(
        self,
        *,
        workspace_id: str,
        provider: str,
        secret_ref: str,
        key_hint: str | None,
        encrypted_secret: EncryptedSecretEnvelope | None = ...,
    ) -> ByokProviderConfig: ...
    def list_byok_providers(self, workspace_id: str) -> list[ByokProviderConfig]: ...
    def get_byok_provider(self, workspace_id: str, provider: str) -> ByokProviderConfig | None: ...
    def delete_byok_provider(self, workspace_id: str, provider: str) -> bool: ...

    # Custom models -----------------------------------------------------------
    def create_custom_model(
        self,
        *,
        owner_user_id: str,
        owner_workspace_id: str,
        name: str,
        base_model_id: str,
        hidden_prompt: str,
        owner_username: str | None = ...,
        markup_basis_points: int = ...,
        enabled: bool = ...,
        slug: str | None = ...,
    ) -> CustomModel: ...
    def list_custom_models_for_user(self, owner_user_id: str) -> list[CustomModel]: ...
    def get_custom_model(self, model_id: str) -> CustomModel | None: ...
    def update_custom_model(
        self,
        model_id: str,
        *,
        owner_user_id: str,
        patch: dict[str, Any],
    ) -> CustomModel | None: ...
    def delete_custom_model(self, model_id: str, *, owner_user_id: str) -> bool: ...

    # User-provided models ----------------------------------------------------
    def create_user_model(
        self,
        *,
        owner_user_id: str,
        owner_workspace_id: str,
        name: str,
        kind: str,
        owner_username: str | None = ...,
        description: str = ...,
        display_identity: str = ...,
        display_name: str = ...,
        endpoint_url: str,
        upstream_model_id: str | None = ...,
        encrypted_endpoint_api_key: EncryptedSecretEnvelope | None = ...,
        endpoint_key_hint: str | None = ...,
        encrypted_signing_secret: EncryptedSecretEnvelope | None = ...,
        supports_streaming: bool = ...,
        heartbeat_interval_seconds: int | None = ...,
        max_concurrency: int = ...,
        prompt_price_microdollars_per_million_tokens: int = ...,
        completion_price_microdollars_per_million_tokens: int = ...,
        human_verified: bool = ...,
        enabled: bool = ...,
        status: str = ...,
        slug: str | None = ...,
    ) -> UserProvidedModel: ...
    def list_user_models_for_user(self, owner_user_id: str) -> list[UserProvidedModel]: ...
    def get_user_model(self, model_id: str) -> UserProvidedModel | None: ...
    def get_user_models_by_ids(
        self,
        model_ids: list[str],
    ) -> dict[str, UserProvidedModel]: ...
    def update_user_model(
        self,
        model_id: str,
        *,
        owner_user_id: str,
        patch: dict[str, Any],
    ) -> UserProvidedModel: ...
    def delete_user_model(self, model_id: str, *, owner_user_id: str) -> bool: ...
    def set_user_model_online(
        self,
        model_id: str,
        *,
        owner_user_id: str,
        online: bool,
    ) -> UserProvidedModel: ...
    def record_user_model_heartbeat(
        self,
        model_id: str,
        *,
        expires_at: str,
    ) -> UserProvidedModel: ...
    def record_user_model_probe(
        self,
        model_id: str,
        *,
        status: str,
        checked_at: str,
    ) -> UserProvidedModel: ...
    def record_user_model_dispatch_result(
        self,
        model_id: str,
        *,
        success: bool,
    ) -> UserProvidedModel: ...
    def acquire_user_model_slot(
        self,
        model_id: str,
        authorization_id: str,
        *,
        limit: int,
        ttl_seconds: int,
    ) -> bool: ...
    def release_user_model_slot(self, model_id: str, authorization_id: str) -> None: ...
    def list_public_user_models(
        self,
        *,
        kind: str | None = ...,
    ) -> list[UserProvidedModel]: ...

    # Broadcast destinations -------------------------------------------------
    def create_broadcast_destination(
        self,
        *,
        workspace_id: str,
        type: str,
        name: str,
        endpoint: str,
        enabled: bool = ...,
        include_content: bool = ...,
        method: str = ...,
        encrypted_api_key: EncryptedSecretEnvelope | None = ...,
        encrypted_headers: EncryptedSecretEnvelope | None = ...,
        header_names: list[str] | None = ...,
    ) -> BroadcastDestination: ...
    def list_broadcast_destinations(self, workspace_id: str) -> list[BroadcastDestination]: ...
    def get_broadcast_destination(
        self, workspace_id: str, destination_id: str
    ) -> BroadcastDestination | None: ...
    def update_broadcast_destination(
        self,
        workspace_id: str,
        destination_id: str,
        **patch: Any,
    ) -> BroadcastDestination | None: ...
    def delete_broadcast_destination(self, workspace_id: str, destination_id: str) -> bool: ...
    def enqueue_broadcast_delivery(
        self,
        *,
        workspace_id: str,
        destination_id: str,
        generation_id: str,
        settle_body: dict[str, Any],
    ) -> BroadcastDeliveryJob: ...
    def due_broadcast_deliveries(self, *, limit: int = ...) -> list[BroadcastDeliveryJob]: ...
    def claim_broadcast_deliveries(
        self,
        *,
        limit: int = ...,
        lease_seconds: int = ...,
    ) -> list[BroadcastDeliveryJob]: ...
    def mark_broadcast_delivery(
        self,
        job_id: str,
        *,
        success: bool,
        error: str | None = ...,
        lease_owner: str | None = ...,
    ) -> BroadcastDeliveryJob | None: ...

    # Asynchronous video jobs -----------------------------------------------
    def design_purchases(self) -> DesignJobs: ...

    def prepare_video_job(self, job: VideoJob) -> tuple[VideoJob, bool]: ...
    def get_video_job(self, job_id: str) -> VideoJob | None: ...
    def get_video_job_for_key(self, job_id: str, key_hash: str) -> VideoJob | None: ...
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
    ) -> VideoJob | None: ...
    def claim_video_jobs(
        self,
        *,
        lease_owner: str,
        limit: int,
        lease_seconds: int,
        excluded_models: frozenset[str] = ...,
    ) -> list[VideoJob]: ...
    def update_video_job(
        self,
        job_id: str,
        *,
        status: str,
        lease_owner: str | None = ...,
        provider_status: str | None = ...,
        generation_id: str | None = ...,
        error: str | None = ...,
        poll_after_seconds: int = ...,
    ) -> VideoJob | None: ...
    def mark_video_job_cleaned(self, job_id: str) -> VideoJob | None: ...

    # Credit ledger -----------------------------------------------------------
    def get_credit_account(self, workspace_id: str) -> CreditAccount | None: ...
    def list_workspace_trust_events(self, workspace_id: str, *, limit: int) -> list[TrustEvent]:
        """Strong, bounded workspace history. A full page may be incomplete."""
        ...
    def credit_event_recorded(self, event_id: str) -> bool:
        """Display only. Actual credits must still use the transactional insert."""
        ...
    def credit_workspace_typed_direct(
        self,
        workspace_id: str,
        amount_microdollars: int,
        event_id: str,
        *,
        provenance: CreditProvenance,
        payment_amount_microdollars: int | None = ...,
        currency: str | None = ...,
        lifetime_topup_user_id: str | None = ...,
        required_owner_user_id: str | None = ...,
    ) -> bool: ...
    def credit_workspace_once(
        self, workspace_id: str, amount_microdollars: int, event_id: str,
        *, required_owner_user_id: str | None = ...,
    ) -> bool: ...
    def record_adverse_trust_event(
        self, event: AdverseTrustEvent
    ) -> AdverseTrustResult: ...
    def list_stale_trust_inbox(
        self, *, older_than: Any
    ) -> tuple[TrustInboxRow, ...]: ...

    # Earnings & movement primitives -----------------------------------------
    def settle_pool_key(
        self, workspace_id: str, key_hash: str, event_id: str, held: int, actual: int,
    ) -> None:
        """Finalize the key side of a guarded Pool debit once, even on a full fill."""
        ...

    def debit_workspace_guarded(
        self,
        workspace_id: str,
        amount_microdollars: int,
        event_id: str,
        *,
        kind: str,
        custom_model_id: str | None = ...,
        authorization_id: str | None = ...,
        remember_refusal: bool = ...,
        pool_key_hash: str | None = ...,
    ) -> str:
        """Conditionally debit a workspace once per ``event_id``.

        Returns one of four strings:

        - ``"accepted"``: debited now, with one credit movement recorded.
        - ``"duplicate"``: ``event_id`` was already used by an accepted debit
          or by another operation in the shared once-only namespace; nothing
          moves. Do not read ``"duplicate"`` as "my debit happened" unless the
          caller owns the id's namespace.
        - ``"insufficient"``: nothing moved and nothing was recorded, so the
          same ``event_id`` may be retried later. Returned on a short balance
          when ``remember_refusal=False``, and in one case when
          ``remember_refusal=True``: when the backend could not read the
          workspace's whole balance (ask again later).
        - ``"refused"``: with ``remember_refusal=True``, the workspace's whole
          available balance (credits minus usage minus reserved; no credit
          account counts as short) was short and the refusal was recorded under
          ``event_id`` in the same transaction as that balance read, with no
          money moved and no credit movement written; or, with
          ``pool_key_hash``, the key could not take the debit
          (``pool_budget.reserve``): the debit was rolled back and the refusal
          recorded in a second transaction, unless the id had an answer by
          then; or ``event_id`` was previously remembered as refused.

        With ``pool_key_hash`` (a Pool hold only: ``kind="auction_hold"`` and
        ``remember_refusal=True``), an accepted debit also books the amount to
        that key's spend counters in the same transaction, and the marker
        remembers the booking for ``settle_pool_key``.

        Once refused, every later valid call with that ``event_id`` returns
        ``"refused"`` and moves nothing regardless of balance,
        ``remember_refusal``, amount, workspace, or kind. Once accepted, every
        later valid call returns ``"duplicate"`` with either flag value.
        Concurrent calls for one ``event_id`` resolve to one first outcome
        (never an acceptance after a remembered refusal, never two debits). A
        remembered refusal consumes ``event_id`` across the shared once-only
        namespace (``credit_workspace_once``, ``credit_workspace_typed_direct``,
        ``credit_user_earnings``, ``transfer_earnings_to_workspace``,
        ``add_lifetime_topup``): each answers as for an already-used id and
        moves nothing.

        All callers should use a caller-owned prefix disjoint from payment
        evidence ids (payment reconciliation treats any marker under a payment
        evidence id as credited). With ``remember_refusal=True`` the store
        checks it: ``kind`` must be one of ``money.REMEMBERED_REFUSAL_KINDS``
        (kinds whose id family no payment, grant or transfer uses) and
        ``event_id`` must be ``kind + ":"`` followed by at least one
        character. Without the flag there is no rule on either.

        On a backend that can spread one balance over several shard rows
        (Spanner), debits target shard zero. An account with one shard row is
        decided in one transaction. With several, if shard zero is short, a
        separate transaction moves idle headroom to shard zero and the debit
        is tried once more. With ``remember_refusal=True`` and an existing
        credit account, the transaction that would otherwise answer for a
        short shard zero (the only one on one shard row, the last one on
        several) first reads every shard row the account is configured with:
        if the whole balance covers the amount it moves the shortfall to shard
        zero and debits in the same transaction (``"accepted"``); if the whole
        balance is short it records the refusal (``"refused"``); if a
        configured row is missing it records nothing and returns
        ``"insufficient"``. With no credit account it records the refusal
        without that read.

        Validation runs before ``event_id`` is looked at on every backend,
        including for already-accepted and already-refused ids: a zero or
        negative amount raises ``ValueError("amount_must_be_positive")`` first,
        then with ``remember_refusal=True`` a kind outside that set raises
        ``ValueError("kind_cannot_remember_refusal")`` and, for a kind in it,
        a non-matching prefix raises
        ``ValueError("event_id_must_start_with_kind")``.
        """
        ...

    def credit_user_earnings(
        self,
        user_id: str,
        amount_microdollars: int,
        event_id: str,
        *,
        custom_model_id: str | None = ...,
        payer_workspace_id: str | None = ...,
    ) -> bool: ...
    def transfer_earnings_to_workspace(
        self,
        user_id: str,
        workspace_id: str,
        amount_microdollars: int,
        event_id: str,
    ) -> str: ...
    def transfer_workspace_credits(
        self,
        sender_workspace_id: str,
        recipient_workspace_id: str,
        amount_microdollars: int,
        transfer_id: str,
        *,
        daily_cap_microdollars: int,
        now: Any | None = ...,
    ) -> tuple[str, CreditMovement | None]: ...
    def get_routable_payout_profile(
        self,
        user_id: str,
    ) -> RoutablePayoutProfile | None: ...
    def get_routable_payout_profile_by_company(
        self,
        routable_company_id: str,
    ) -> RoutablePayoutProfile | None: ...
    def upsert_routable_payout_profile(
        self,
        profile: RoutablePayoutProfile,
    ) -> RoutablePayoutProfile: ...
    def reserve_earnings_cashout(
        self,
        cashout: EarningsCashout,
        *,
        idempotency_entity_id: str,
    ) -> tuple[str, EarningsCashout | None]: ...
    def get_earnings_cashout(
        self,
        user_id: str,
        payout_id: str,
    ) -> EarningsCashout | None: ...
    def get_earnings_cashout_by_routable_payable(
        self,
        routable_payable_id: str,
    ) -> EarningsCashout | None: ...
    def get_earnings_cashout_by_external_id(
        self,
        external_id: str,
    ) -> EarningsCashout | None: ...
    def list_earnings_cashouts(
        self,
        user_id: str,
        *,
        limit: int = ...,
    ) -> list[EarningsCashout]: ...
    def mark_earnings_cashout(
        self,
        user_id: str,
        payout_id: str,
        *,
        state: str,
        routable_payable_id: str | None = ...,
        routable_status: str | None = ...,
        error_code: str | None = ...,
        increment_attempts: bool = ...,
    ) -> EarningsCashout | None: ...
    def release_earnings_cashout(
        self,
        user_id: str,
        payout_id: str,
        *,
        state: str,
        routable_status: str | None = ...,
        error_code: str | None = ...,
    ) -> tuple[str, EarningsCashout | None]: ...
    def ensure_earnings_account(self, user_id: str) -> None: ...
    def earnings_summary(
        self,
        user_id: str,
        *,
        allow_stale: bool = ...,
    ) -> dict[str, int]: ...
    def list_credit_movements(
        self,
        account_id: str,
        *,
        kinds: list[str] | None = ...,
        limit: int = ...,
        before: str | None = ...,
    ) -> list[CreditMovement]: ...
    def custom_model_earnings_by_model(
        self,
        user_id: str,
        *,
        since: str,
    ) -> dict[str, int]: ...
    def add_lifetime_topup(
        self,
        user_id: str,
        amount_microdollars: int,
        event_id: str,
    ) -> bool: ...
    def get_lifetime_topup_microdollars(
        self,
        user_id: str,
        *,
        allow_stale: bool = ...,
    ) -> int: ...

    def reserve(
        self,
        workspace_id: str,
        key_hash: str,
        amount_microdollars: int,
        *,
        idempotency_key: str | None = ...,
        key_reserved_microdollars: int | None = ...,
    ) -> Reservation: ...
    def settle(self, reservation_id: str, actual_microdollars: int) -> None: ...
    def refund(self, reservation_id: str) -> None: ...
    def update_auto_refill_settings(
        self,
        workspace_id: str,
        *,
        enabled: bool,
        threshold_microdollars: int,
        amount_microdollars: int,
    ) -> CreditAccount | None: ...
    def set_stripe_customer(
        self,
        workspace_id: str,
        *,
        customer_id: str,
        payment_method_id: str | None = ...,
        reset_declines: Literal["", "keep_wait", "now"] = ...,
    ) -> CreditAccount | None: ...
    def clear_stripe_payment_method(self, workspace_id: str) -> CreditAccount | None: ...
    def claim_auto_refill(
        self, expected: CreditAccount, *, candidate: str, payload_hash: str,
    ) -> tuple[str, str | None]: ...
    def record_auto_refill_outcome(
        self, workspace_id: str, *, status: str, attempt_key: str | None = ...
    ) -> CreditAccount | None: ...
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
        initiating_user_invalid: bool = ...,
        failed_at: str | None = ...,
    ) -> TopupFailureNotice | None: ...
    def record_topup_session_expired(
        self,
        workspace_id: str,
        *,
        payment_intent_id: str,
        now: datetime,
        current_credits_microdollars: int,
    ) -> bool: ...
    def get_topup_failure_notice(self, workspace_id: str) -> TopupFailureNotice | None: ...
    def claim_topup_failure_email(
        self,
        workspace_id: str,
        user_id: str,
        payment_intent_id: str,
        now: datetime,
        *,
        expected_failure_event_id: str | None,
        expected_recipient_email: str,
    ) -> TopupFailureEmailClaim | None: ...
    def release_topup_failure_email_claim(
        self,
        workspace_id: str,
        user_id: str,
        payment_intent_id: str,
        *,
        claim_token: str,
        previous_last_sent_at: str | None,
    ) -> None: ...

    # Gateway authorizations --------------------------------------------------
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
        key_reserved_microdollars: int,
        authorization_id: str | None = ...,
        requested_model_id: str | None = ...,
        candidate_model_ids: list[str] | None = ...,
        region: str | None = ...,
        endpoint_id: str | None = ...,
        candidate_endpoint_ids: list[str] | None = ...,
        idempotency_key: str | None = ...,
        tags: dict[str, str] | None = ...,
        idempotency_fingerprint: str | None = ...,
        app_id: str = ...,
        app_markup_basis_points: int = ...,
        receipt_fee_basis_points: int = ...,
        rampart_fee_basis_points: int = ...,
        app_owner_user_id: str = ...,
        custom_model_id: str | None = ...,
        custom_model_revision: int | None = ...,
        custom_model_markup_basis_points: int = ...,
        custom_model_owner_user_id: str = ...,
        user_provided_model_id: str | None = ...,
        user_provided_model_revision: int | None = ...,
        user_model_prompt_price_microdollars_per_m: int | None = ...,
        user_model_completion_price_microdollars_per_m: int | None = ...,
        user_model_owner_user_id: str | None = ...,
        additional_cost_reservation_microdollars: int = ...,
        native_batch_eligible: bool = ...,
        video_pricing_snapshot: str | None = ...,
        pricing_snapshot: str | None = ...,
        candidate_tariffs: str | None = ...,
        stage_d_reason: str | None = ...,
        # Deferred settlement. `settlement="deferred_home"` records that this
        # spend is debt owed to the home plane's ledger rather than a debit
        # here; `expires_at` is what lets the reaper reclaim its admitted
        # estimate if settle never arrives. `deferred_cap_microdollars`, when
        # given, makes this call the ADMISSION point: the outstanding counter
        # moves in the same transaction as the authorization insert, and
        # DeferredSettlementCapReached is raised if the cap refuses.
        settlement: str = ...,
        expires_at: str | None = ...,
        deferred_cap_microdollars: int | None = ...,
        invocation_nonce: str | None = ...,
        expected_pause_epoch: int | None = ...,
        gateway_request_id: str | None = ...,
        created_at: str | None = ...,
    ) -> GatewayAuthorization: ...
    def get_gateway_authorization(self, authorization_id: str) -> GatewayAuthorization | None: ...
    def get_gateway_authorization_by_gateway_request_id(
        self, gateway_request_id: str
    ) -> GatewayAuthorization | None: ...
    def get_gateway_authorization_by_idempotency_key(
        self, workspace_id: str, key_hash: str, idempotency_key: str
    ) -> GatewayAuthorization | None: ...
    def mark_gateway_authorization_settled(self, authorization_id: str) -> None: ...
    def finalize_gateway_authorization(
        self,
        authorization_id: str,
        *,
        success: bool,
        actual_microdollars: int,
        selected_usage_type: UsageType | str,
        generation: Generation | None = ...,
    ) -> bool: ...

    # Generations + activity --------------------------------------------------
    def add_generation(self, generation: Generation) -> None: ...
    def record_prepaid_generation(self, generation: Generation) -> bool:
        """Record usage that has already been paid for. No money moves.

        Writes one generation record and queues its Activity row, exactly
        once per ``generation.id``. Returns ``True`` when this call recorded
        the generation and ``False`` when a record with that id already
        existed.

        Settlement is the only other writer of a generation record and its
        Activity row, and it also charges. A caller that took the buyer's
        money earlier, as a hold, calls this instead, so the usage still
        shows on the Activity page, in ``GET /generation``, in the usage
        series and in the analytics rows.

        Exactly once. A call with an id that is already recorded changes
        nothing: the stored record stays as first written, whatever the
        replay carries, and no second Activity row is queued. Concurrent
        first calls resolve to one ``True``; the others answer ``False`` and
        none raises because another won. The existence check, the record and
        the Activity row commit in one transaction: on Spanner reads by
        primary key followed by inserts; on PostgreSQL an insert-once of the
        generation entity that gates the outbox insert; in memory under the
        store lock, where the store keeps the fresh record. Like any write the
        call can fail on a storage outage or on sustained contention; calling
        again with the same generation is then safe.

        No money, no counters. Never changes a credit balance, never writes a
        credit movement or a reservation, never touches an API key's usage or
        limit counters, never records a provider benchmark sample, never
        records earnings or a payout.

        Refusals. A ``ValueError`` before anything is read or written, the
        same on every backend; ``prepaid_usage.checked_prepaid_generation``
        lists every rule and their order, and says field by field why every
        store takes what is accepted; what follows is a summary. Every store
        writes a fresh record built from the checked values, never the
        caller's object, and an attribute which is not a field is not stored.
        The record must be exactly a ``Generation`` that holds plain values:
        text exactly ``str``, a whole number exactly ``int``, a flag exactly
        ``bool``, never an instance of a subclass.
        ``id`` (at most 128 characters), ``workspace_id`` (64) and
        ``key_hash`` (128) must be text, the two ids not empty, and the two
        ids may hold only ASCII letters and digits and
        ``. _ : -``; ``tool_calls`` must be ``None``, ``app_categories`` a
        list of text and ``tags`` a ``dict`` of text to text (exactly a
        ``list`` and a ``dict``), each of at most 1,000 entries; the record
        may hold at most 32,768 characters of text in all, and no text
        anywhere in it may hold a NUL character or a surrogate code
        point; the cost and the token counts must be
        whole numbers from zero to 2**63 - 1, and so must each duration
        that is known (``None`` says it is not), and the operator's cost and
        the video duration when known; each client-telemetry
        number that is known must fit its analytics column; the speed must
        be exactly a ``float`` or a whole number, from zero to 2**53
        (negative zero is refused), and not so small that the
        generation time readers derive from it leaves that range;
        ``usage_type`` must be Credits; no markup and no BYOK reference
        amount; ``created_at`` must be a UTC time written
        ``YYYY-MM-DDTHH:MM:SSZ`` or with milliseconds,
        ``YYYY-MM-DDTHH:MM:SS.mmmZ`` (the two forms ``iso_now()`` and the
        gateway write), in a year from 1900 to 2299.
        The rules run on every call, so a replay that breaks one is refused
        too, whether or not its id is recorded. A refused generation leaves
        nothing behind and does not use up its id.

        Activity delivery. The Activity row goes to the backend's
        operational-analytics writer. With the durable outbox (what
        production runs) it is one outbox row in the same transaction. With
        no writer configured the generation is still recorded, ``True`` is
        still returned and nothing is queued. The direct sink does not ride
        the transaction, by design: there a call that loses a race, or whose
        transaction is retried, may publish its own row as well. The
        analytics table collapses rows that share a workspace, a
        ``created_at`` and an id, so concurrent calls for one id should
        carry the same content: with the direct sink Activity can otherwise
        show the content of a call that answered ``False``.

        How long ``False`` is answered: for as long as the backend holds the
        record. Spanner with generation records deletes the row 30 days after
        it was written, so a replay later than that records again; a caller
        that may replay that late needs its own applied marker. Spanner
        looks where ``get_generation`` reads: with generation records on, in
        the record and then in the older generation entity, so an id either
        holds is recorded already; with them off, in the older entity only.
        Turning generation records off after prepaid generations were
        recorded therefore lets their ids be recorded again.

        What a Pool fill sets (the constants are in ``prepaid_usage``):
        ``provider = "pool"``, the marker analytics queries filter on, which
        is never a provider registry key and which no buyer-visible shape
        shows; ``provider_name = pool_provider_name(name)``, ``"Pool"`` or,
        once the seller chose to be named, ``"<name> via Pool"``; ``model``
        the model that served and ``requested_model`` the alias the buyer
        asked for; ``usage_type = UsageType.CREDITS``;
        ``total_cost_microdollars`` what the fill cost the buyer;
        ``key_hash`` the buyer key's ``ApiKey.hash`` (the key id, not its
        ``lookup_hash``): per-key Activity filters match on it, and a scoped
        key reads through ``GET /generation`` only the generations it made;
        ``streamed = False`` and ``usage_estimated = False``; ``tool_calls``
        left ``None``; and one ``created_at`` that is the same on every
        replay. Apart from ``usage_type`` and ``tool_calls``, the method
        itself does not require these values.

        Known limits of this version. The usage is not added to any API
        key's usage counter. The credits page's own "used" total does not
        include it: the money left the balance earlier, as a hold. No
        provider benchmark sample is written, so the usage is in no provider
        benchmark and in no ranking built from benchmarks. What is built
        from the Activity rows does count it: the public app directory, for
        one, adds its tokens to the app the record names, as usage that is
        not confidential (``pool`` is no provider registry key). A record
        carries no tool calls, and at most 32,768 characters of text.
        """
        ...
    def record_client_events_batch(self, payload: dict[str, Any]) -> None: ...
    def record_provider_benchmark(self, sample: ProviderBenchmarkSample) -> None: ...
    def provider_benchmark_samples(
        self,
        *,
        date: str | None = ...,
        provider: str | None = ...,
        model: str | None = ...,
        limit: int = ...,
    ) -> list[ProviderBenchmarkSample]: ...
    def provider_route_benchmark_samples(
        self,
        *,
        cutoff: str,
        per_route_limit: int,
        limit: int,
    ) -> list[ProviderBenchmarkSample]: ...
    def provider_account_refusal_samples(
        self,
        *,
        cutoff: str,
        per_route_limit: int,
        limit: int,
    ) -> list[ProviderBenchmarkSample]: ...
    def record_synthetic_probe_sample(self, sample: SyntheticProbeSample) -> None: ...
    def synthetic_probe_samples(
        self,
        *,
        date: str | None = ...,
        target: str | None = ...,
        probe_type: str | None = ...,
        monitor_region: str | None = ...,
        limit: int = ...,
    ) -> list[SyntheticProbeSample]: ...
    def synthetic_rollups(
        self,
        *,
        period: str | None = ...,
        since: str | None = ...,
        until: str | None = ...,
        include_histograms: bool = ...,
        limit: int = ...,
    ) -> list[SyntheticRollup]: ...
    # Operational-analytics drain freshness -----------------------------------
    # Declared on the Protocol, not duck-typed off STORE, so a backend that
    # forgets it is a mypy error rather than a cloud that quietly publishes no
    # drain signal. That omission is the exact shape of the AWS-EU outage of
    # 2026-08-02..17: the drain was absent and the only alarm was the drain's.
    def operational_analytics_outbox_freshness(self) -> OutboxFreshness: ...
    def reconcile_generation_activity(
        self,
        workspace_id: str,
        *,
        date: str | None = ...,
        limit: int = ...,
    ) -> int: ...
    def get_generation(self, generation_id: str) -> Generation | None: ...
    def activity(
        self,
        workspace_id: str,
        *,
        api_key_hash: str | None = ...,
        date: str | None = ...,
        tag_key: str | None = ...,
        tag_value: str | None = ...,
        group_by_tag: str | None = ...,
    ) -> list[dict[str, Any]]: ...
    def activity_events(
        self,
        workspace_id: str,
        *,
        api_key_hash: str | None = ...,
        date: str | None = ...,
        limit: int = ...,
        tag_key: str | None = ...,
        tag_value: str | None = ...,
    ) -> list[dict[str, Any]]: ...
    def activity_result(
        self,
        workspace_id: str,
        *,
        api_key_hash: str | None = ...,
        date: str | None = ...,
        tag_key: str | None = ...,
        tag_value: str | None = ...,
        group_by_tag: str | None = ...,
    ) -> Any: ...
    def activity_events_result(
        self,
        workspace_id: str,
        *,
        api_key_hash: str | None = ...,
        date: str | None = ...,
        limit: int = ...,
        tag_key: str | None = ...,
        tag_value: str | None = ...,
    ) -> Any: ...
    # Console tag panel: keys seen since ``start_at``, a breakdown by one
    # key's values, and the newest generations carrying one tag.
    def activity_tag_summary(
        self,
        workspace_id: str,
        *,
        start_at: str,
        group_by: str | None = ...,
        tag_key: str | None = ...,
        tag_value: str | None = ...,
    ) -> dict[str, Any]: ...
    def activity_tag_events(
        self,
        workspace_id: str,
        *,
        start_at: str,
        tag_key: str,
        tag_value: str | None = ...,
        limit: int = ...,
    ) -> Any: ...
    def usage_series(
        self,
        workspace_id: str,
        *,
        window_minutes: int,
        granularity: str,
        api_key_hash: str | None = ...,
        by_model: bool = ...,
    ) -> dict[str, Any]: ...

    # Append-only inference-receipt key log ---------------------------------
    def observe_receipt_key(
        self, record: ReceiptKey, *, refresh_last_seen: bool = ...
    ) -> str: ...
    def list_receipt_keys(
        self,
        *,
        limit: int = ...,
        kid: str | None = ...,
        after: tuple[str, str] | None = ...,
        phase: str | None = ...,
        legacy_after: str | None = ...,
    ) -> list[ReceiptKey]: ...

    # Attested gateway boot identity (Stage D heartbeats) -------------------
    def observe_gateway_boot(self, record: GatewayBoot) -> GatewayBoot: ...
    def get_gateway_boot(self, kid: str) -> GatewayBoot | None: ...

    # Rate limiting -----------------------------------------------------------
    def hit_rate_limit(
        self,
        *,
        namespace: str,
        subject: str,
        limit: int,
        window_seconds: int,
        now: datetime | None = ...,
    ) -> RateLimitHit: ...
    # A short-lived value under (namespace, subject): one keyed write, one
    # keyed read, gone once ttl_seconds pass. It lives beside the rate-limit
    # counters, so Spanner's rate_limit retention removes it a day after.
    def put_ephemeral_marker(
        self,
        *,
        namespace: str,
        subject: str,
        value: str,
        ttl_seconds: int,
        now: datetime | None = ...,
    ) -> None: ...
    def get_ephemeral_marker(
        self, *, namespace: str, subject: str, now: datetime | None = ...,
    ) -> str | None: ...

    # Persistent restore-fence mark for each Pool exchange database, keyed by
    # its twelve-character lowercase hexadecimal book identifier.
    def get_pool_book_mark(self, book_id: str) -> int | None: ...
    def put_pool_book_mark(self, book_id: str, mark: int) -> None: ...

    # Persistent operator pause switch for Pool rounds, shared across every runner.
    def get_pool_rounds_paused(self) -> bool: ...
    def put_pool_rounds_paused(self, paused: bool) -> None: ...


@runtime_checkable
class TypedBillingStore(Protocol):
    """Optional capability: a store backed by the typed Spanner counter tables
    (tr_credit_balance / tr_key_limit) with the conditional-DML authorize/finalize
    path (the deadlock-fix billing cutover). The Spanner store implements it;
    InMemoryStore does not.

    Callers guard with ``isinstance(store, TypedBillingStore)`` instead of
    ``getattr(store, "authorize_gateway_typed", None)`` — the capability check
    mypy also understands (it narrows the type so the typed calls are statically
    verified), turning a stringly-typed probe on the authorization path back
    into a compile-time contract. These methods are deliberately NOT on the base
    ``Store`` protocol: they only exist on the typed backend, and the base
    surface must stay backend-symmetric.
    """

    def authorize_gateway_typed(
        self,
        *,
        workspace_id: str,
        key_hash: str,
        authorization_id: str | None = ...,
        estimate: int,
        # The credit hold the counters take when it differs from the
        # estimate, the spend ceiling the authorization row keeps
        # (authorize_candidates.hold_output_tokens); None holds the estimate.
        reservation: int | None = ...,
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
        app_id: str = ...,
        app_markup_basis_points: int = ...,
        receipt_fee_basis_points: int = ...,
        rampart_fee_basis_points: int = ...,
        app_owner_user_id: str = ...,
        key_usage_shards: int = ...,
        skip_key_limit: bool = ...,
        speculate_key_limit: bool = ...,
        strict_budget: bool = ...,
        strict_budget_alert_only: bool = ...,
        tags: dict[str, str] | None = ...,
        custom_model_id: str | None = ...,
        custom_model_revision: int | None = ...,
        custom_model_markup_basis_points: int = ...,
        custom_model_owner_user_id: str = ...,
        user_provided_model_id: str | None = ...,
        user_provided_model_revision: int | None = ...,
        user_model_prompt_price_microdollars_per_m: int | None = ...,
        user_model_completion_price_microdollars_per_m: int | None = ...,
        user_model_owner_user_id: str | None = ...,
        additional_cost_reservation_microdollars: int = ...,
        native_batch_eligible: bool = ...,
        expires_at: Any = ...,
        window_limits: dict[str, int] | None = ...,
        video_pricing_snapshot: str | None = ...,
        pricing_snapshot: str | None = ...,
        candidate_tariffs: str | None = ...,
        stage_d_reason: str | None = ...,
        stage_d_prompt_tokens: int | None = ...,
        peanut_open_ms: int | None = ...,
        stage_d_max_output_tokens: int | None = ...,
        stage_d_boot_kid: str | None = ...,
        invocation_nonce: str | None = ...,
        gateway_request_id: str | None = ...,
        created_at: datetime | None = ...,
        fastpath_envelope: str | None = ...,
        fastpath_end_of_life: str | None = ...,
        fastpath_lease_id: str | None = ...,
        fastpath_mark: Callable[[GatewayAuthorization], str | None] | None = ...,
        fastpath_reservation_id: str | None = ...,
        lease_headroom_503: bool = ...,
        lease_headroom_floor: int = ...,
    ) -> tuple[str, GatewayAuthorization | None]: ...

    def typed_finalize_gateway_authorization(
        self,
        authorization_id: str,
        *,
        success: bool,
        actual_microdollars: int,
        selected_usage_type: UsageType | str,
        generation: Generation | None = ...,
        user_model_payout: UserModelPayout | None = ...,
        app_markup_payout: AppMarkupPayout | None = ...,
        custom_model_markup_payout: CustomModelMarkupPayout | None = ...,
    ) -> bool: ...

    def typed_finalize_gateway(self, **kwargs: Any) -> dict[str, Any]: ...

    def read_typed_reservation(self, reservation_id: str) -> dict[str, Any] | None: ...

    def is_typed_reservation(self, reservation_id: str | None, authorization_id: str) -> bool: ...

    def get_typed_authorization_by_idempotency(
        self, workspace_id: str, key_hash: str, idempotency_key: str
    ) -> GatewayAuthorization | None: ...

    def typed_credit_snapshot(self, workspace_id: str) -> tuple[int, int, int] | None: ...


class SnapshotReaperStore(Protocol):
    """Optional typed-Spanner capability for decision 70's rich reap result."""

    def reap_expired_reservations_result(
        self,
        *,
        now: Any,
        limit: int = ...,
        snapshot_booking_enabled: bool = ...,
    ) -> Any: ...


# Optional observation contract, deliberately separate from money-capable Store.
class ShadowTransaction(Protocol):
    def get(self, table: str, identity: str) -> dict[str, Any] | None: ...
    def put(self, table: str, identity: str, value: dict[str, Any]) -> None: ...


class ShadowStore(Protocol):
    def transaction(self, operation: Any) -> Any: ...
    def read(self, table: str, identity: str) -> dict[str, Any] | None: ...
    def ready(self) -> None: ...
    def resolve(self, lookup: str, now: int) -> dict[str, Any]: ...
    def boot(self, kid: str) -> Any: ...
