#!/usr/bin/env bash
# Phase 4: parallel Cloud Run rollout across every control-plane region, then
# attach a Serverless NEG per region to the global LB backend service so
# trustedrouter.com routes to the nearest healthy region. Finally ensures the
# HTTP -> HTTPS redirect on :80.

# Temporary compatibility bridge for the legacy all-routes service.  Requiring
# an explicit caller opt-in keeps a direct invocation fail-closed before it can
# read or mutate cloud state; the guarded deploy workflow is the sole
# production caller that supplies it.  Delete this block and both emitted env
# vars when the six-service cutover in #712 lands.
ALLOW_DEPLOYED_COMBINED_SURFACE="${TR_ALLOW_DEPLOYED_COMBINED_SURFACE:-false}"
if [ "$ALLOW_DEPLOYED_COMBINED_SURFACE" != "true" ]; then
  echo "refusing legacy combined rollout: set TR_ALLOW_DEPLOYED_COMBINED_SURFACE=true" >&2
  exit 1
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=scripts/deploy/_deploy_hold.sh
source "${SCRIPT_DIR}/_deploy_hold.sh"
# Audit evidence needs an exact source identity, not the short display release
# or the separate enclave repository's trust-metadata commit.
CHECKOUT_REVISION="$(git -C "${SCRIPT_DIR}/../.." rev-parse HEAD 2>/dev/null || true)"
SOURCE_REVISION="${TR_DEPLOY_SOURCE_REVISION:-$CHECKOUT_REVISION}"
RELEASE_ID="${TR_DEPLOY_RELEASE_ID:-${SOURCE_REVISION:0:7}}"
if [[ ! "$SOURCE_REVISION" =~ ^[0-9a-f]{40}$ ]] ||
   [[ ! "$RELEASE_ID" =~ ^[0-9a-f]{7,40}$ ]] ||
   [[ "$SOURCE_REVISION" != "$RELEASE_ID"* ]] ||
   { [[ -n "$CHECKOUT_REVISION" ]] && [[ "$SOURCE_REVISION" != "$CHECKOUT_REVISION" ]]; }; then
  echo "refusing rollout: exact source revision must match the checkout and release" >&2
  exit 1
fi

# shellcheck source=scripts/deploy/_lib.sh
source "${SCRIPT_DIR}/_lib.sh"
# shellcheck source=scripts/deploy/deploy_mutex.sh
source "${SCRIPT_DIR}/deploy_mutex.sh"
# shellcheck source=scripts/deploy/_cloud_run_revision_probe.sh
source "${SCRIPT_DIR}/_cloud_run_revision_probe.sh"
# The fast path's workspace lists (TR_FASTPATH_PILOT_WORKSPACES, empty in all
# mode, TR_FASTPATH_PILOT_EXCLUDE, and whose settles and heartbeats are
# marked), shared with the enabler job's script.
# shellcheck source=scripts/deploy/fastpath_lists.sh
source "${SCRIPT_DIR}/fastpath_lists.sh"
# Pool (token auction) opt-in mode, Cloud SQL lookup, and workspace allow-list.
# shellcheck source=scripts/deploy/pool_settings.sh
source "${SCRIPT_DIR}/pool_settings.sh"
# Read-only pre-lock check shared with deploy-production.yml (admit-cloud).
# shellcheck source=scripts/deploy/rollout_preflight.sh
source "${SCRIPT_DIR}/rollout_preflight.sh"

# Every deploy leaves the service at this ingress in each region it touches:
# the deploy call below carries it. Ingress is a setting of the service, not
# of a revision, so a region that had drifted is closed for its serving
# revision too. The service sits behind the external load balancer. With
# `all`, a caller reaches its run.app URL directly and skips Cloud Armor and
# everything else the balancer enforces (found in three regions on
# 2026-11-16); `internal` would shut out the balancer itself. Checked before
# the mutex and before any cloud mutation.
case "$TR_CLOUD_RUN_INGRESS" in
  internal-and-cloud-load-balancing) ;;
  *)
    echo "refusing rollout: TR_CLOUD_RUN_INGRESS must be internal-and-cloud-load-balancing, got '${TR_CLOUD_RUN_INGRESS}'" >&2
    exit 1
    ;;
esac

# Pool (the token auction) is switched by TR_POOL_DEPLOY alone, read afresh on
# every release and never inherited from the serving revision. Unset or 0 is
# the release as it was before Pool: no Pool setting and no cloud call from
# here. Otherwise the allow-list and the exchange database's address and
# certificate authority are resolved now, before the deploy mutex and before
# any cloud mutation, so a value that cannot be used stops the release with
# nothing changed.
if ! POOL_DEPLOY_MODE="$(pool_deploy_mode)"; then
  exit 1
fi
if [ "$POOL_DEPLOY_MODE" != "off" ]; then
  pool_disable_gcloud_http_logging
  pool_resolve_allow_list "$POOL_DEPLOY_MODE" || exit 1
  pool_resolve_selling_list || exit 1
  pool_resolve_database || exit 1
fi

# Read the metadata inventory once, before the deploy mutex, so a missing
# required deploy-address secret stops the release with nothing reserved and
# probing every optional name below avoids per-secret `secrets describe` ERROR
# audit events. The inventory contains names only, never secret values. Failure
# to list is fatal so an IAM or API outage cannot silently strip bindings.
OPTIONAL_SECRET_NAMES=""
if ! OPTIONAL_SECRET_NAMES="$(gc secrets list --format='value(name)')"; then
  log "cannot list optional secret inventory"
  exit 1
fi

# Reuse OPTIONAL_SECRET_NAMES so the inventory is listed once while verifying
# each required deploy-address secret has an ENABLED latest version and the
# primary revision read will succeed before acquiring the deploy mutex. The
# authoritative primary read under the lock below remains unchanged.
run_rollout_preflight "$OPTIONAL_SECRET_NAMES" 1 || exit 1

WARM_PROBE_TAG="staged-probe"
WARM_PROBE_REGIONS=()
WARM_PROBE_CLEANUP_REQUIRED=0

release_rollout_deploy_mutex() {
  local rollout_status=$?
  # Finish the release uninterrupted; a signal here would leak the mutex
  # until its TTL.
  trap '' INT TERM
  trap - EXIT
  # A failed no-traffic warm must not leave its immutable revision minimum
  # activated by a tag. Once untagged and absent from the traffic split, Cloud
  # Run allocates zero instances to the failed candidate.
  if [ "$rollout_status" -ne 0 ] &&
     [ "$WARM_PROBE_CLEANUP_REQUIRED" -eq 1 ]; then
    local cleanup_region
    for cleanup_region in "${WARM_PROBE_REGIONS[@]}"; do
      if ! cloud_run_probe_tag_remove \
          "$SERVICE" "$cleanup_region" "$PROJECT_ID" "$WARM_PROBE_TAG"; then
        log "CRITICAL: failed warm left ${WARM_PROBE_TAG} cleanup required in ${cleanup_region}"
      fi
    done
  fi
  if [ "${DEPLOY_MUTEX_SCOPE_OWNS_LOCK:-0}" -eq 1 ]; then
    deploy_mutex_finish "$rollout_status" || rollout_status=1
  fi
  exit "$rollout_status"
}
trap release_rollout_deploy_mutex EXIT
# Funnel signals through EXIT: a SIGTERM from workflow cancellation (or Ctrl-C
# on a manual run) must still run the trap, which now also owns removing the
# staged-probe tag from a failed warm — a tagged candidate keeps its baked
# revision minimum allocated at 0% traffic, which is paid capacity.
trap 'exit 130' INT
trap 'exit 143' TERM

# The workflow exports its outer lock through GITHUB_ENV. A direct operator
# invocation has no such operation and owns this script-level scope instead.
export TR_DEPLOY_MUTEX_CLOUD=gcp
if [ -z "${TR_DEPLOY_MUTEX_OPERATION:-}" ]; then
  deploy_mutex_acquire
fi
deploy_mutex_assert

TRUST_SOURCE_COMMIT=""
TRUST_IMAGE_REFERENCE=""
TRUST_IMAGE_DIGEST=""
TRUST_JSON=""
if [ -f "$TRUST_FILE" ]; then
  TRUST_JSON="$(cat "$TRUST_FILE")"
elif [ -n "${TRUST_FILE_URL:-}" ]; then
  TRUST_JSON="$(curl -fsSL --max-time 10 "$TRUST_FILE_URL" 2>/dev/null || true)"
fi
if [ -n "$TRUST_JSON" ]; then
  TRUST_SOURCE_COMMIT="$(python3 -c 'import json,sys; d=json.load(sys.stdin); print(d.get("source_commit", "") if isinstance(d, dict) else "")' <<<"$TRUST_JSON")"
  TRUST_IMAGE_REFERENCE="$(python3 -c 'import json,sys; d=json.load(sys.stdin); print(d.get("image_reference", "") if isinstance(d, dict) else "")' <<<"$TRUST_JSON")"
  TRUST_IMAGE_DIGEST="$(python3 -c 'import json,sys; d=json.load(sys.stdin); print(d.get("image_digest", "") if isinstance(d, dict) else "")' <<<"$TRUST_JSON")"
fi


SECRET_ENVS=(
  "TR_SENTRY_DSN=trustedrouter-sentry-dsn:latest"
  "TR_STRIPE_SECRET_KEY=trustedrouter-stripe-secret-key:latest"
  "TR_STRIPE_WEBHOOK_SECRET=trustedrouter-stripe-webhook-secret:latest"
  # Existing codes must stay readable even when new purchases are paused.
  # Pin the keyring across all issuing regions; see docs/gift-cards.md.
  "TR_GIFT_CARD_SECRET=trustedrouter-gift-card-keyring:1"
  "TR_INTERNAL_GATEWAY_TOKEN=trustedrouter-internal-gateway-token:latest"
  # Operator and inbox addresses from infra/deploy_address_secrets.tf; versions
  # are added by hand, and presence is checked before the mutex above.
  "TR_OPERATOR_IDENTITIES=trustedrouter-operator-identities:latest"
  "TR_RETIREMENT_NOTICES_PREVIEW_EMAIL=trustedrouter-retirement-notices-preview-email:latest"
  "TR_PARTNER_INQUIRY_EMAIL=trustedrouter-partner-inquiry-email:latest"
  # Async settle purpose key, design runbook step 2: the Ed25519 PEM is a Secret
  # Manager version mounted as a FILE at this path, never an environment value.
  # Mandatory on purpose: a missing secret must fail the deploy loudly instead of
  # shipping a revision whose signer silently loads as absent.
  "/secrets/async-settle/ticket.pem=trustedrouter-async-settle-ticket-key:latest"
)
# Retired environment bindings remain on Cloud Run until explicitly removed.
REMOVE_SECRET_ENVS=(
  "TR_GOOGLE_ADS_CONVERSION_FEED_PASSWORD"
  "TR_OPS_CHAT_WEBHOOK_SECRET"
  "TR_LIGHTNING_FUNDING_TOKEN"
)

# E2 routing snapshot publication, dark (docs/design/routing-snapshot-v1.md,
# "Publishing"). Literals here, never read from the caller or a previous
# revision. The Ed25519 signing key is a Secret Manager version mounted as a
# FILE and pinned by its number, never latest, so every instance and every
# restart signs with one key; the public key beside it is that version's
# public half, the pin the publisher checks the mounted key against and the
# trust anchor Go is given. Version 1 was created on 2026-10-22 (runbook step
# 2), mounted and pinned here (step 4), and publishing is on (step 5): the
# route answers the edge's token on the combined/internal surfaces; nothing
# consumes it until the fast path nodes carry the snapshot attributes.
# docs/runbooks/routing-snapshot-key.md.
ROUTING_SNAPSHOT_PUBLISH_ENABLED=true
ROUTING_SNAPSHOT_KEY_SECRET="trustedrouter-routing-snapshot-signing-key"
ROUTING_SNAPSHOT_KEY_VERSION="1"
ROUTING_SNAPSHOT_KEY_PATH="/secrets/routing-snapshot/signing.pem"
ROUTING_SNAPSHOT_KID="tr-routing-snapshot-2026-10a"
ROUTING_SNAPSHOT_PUBLIC_KEY="oTQF4Efsi6G7_38Nca4HjiB7QUoNDkNSzaOw26Kt9IM"
if [ -n "$ROUTING_SNAPSHOT_KEY_VERSION" ] &&
   [[ ! "$ROUTING_SNAPSHOT_KEY_VERSION" =~ ^[1-9][0-9]*$ ]]; then
  echo "refusing rollout: the routing snapshot key version must be a number, never latest" >&2
  exit 1
fi
case "$ROUTING_SNAPSHOT_PUBLISH_ENABLED" in
  false) ;;
  true)
    if [ -z "$ROUTING_SNAPSHOT_KEY_VERSION" ] ||
       [[ ! "$ROUTING_SNAPSHOT_PUBLIC_KEY" =~ ^[A-Za-z0-9_-]{43}$ ]]; then
      echo "refusing rollout: routing snapshot publishing needs a pinned key version and its public key" >&2
      exit 1
    fi
    ;;
  *)
    echo "refusing rollout: routing snapshot publishing must be true or false" >&2
    exit 1
    ;;
esac
ROUTING_SNAPSHOT_KEY_FILE=""
if [ -n "$ROUTING_SNAPSHOT_KEY_VERSION" ]; then
  SECRET_ENVS+=("${ROUTING_SNAPSHOT_KEY_PATH}=${ROUTING_SNAPSHOT_KEY_SECRET}:${ROUTING_SNAPSHOT_KEY_VERSION}")
  ROUTING_SNAPSHOT_KEY_FILE="$ROUTING_SNAPSHOT_KEY_PATH"
fi

# E2 edge policy publication (docs/design/fast-admission-e2-decide.md section
# 4, stage I1): the live facts the edge gates on, signed with the routing
# snapshot key above under its own typ. A literal, never read from the caller
# or a previous revision. On, GET /internal/fastpath/edge-policy answers the
# edge's token on the combined surface; a poll signs at most once per 15 s per
# instance, and an instance nobody polls signs nothing. The way back is false
# and a deploy: the route is gone (404), the edge keeps its last copy until
# that copy's not_after (60 s), then passes every request to Python.
EDGE_POLICY_PUBLISH_ENABLED=true
case "$EDGE_POLICY_PUBLISH_ENABLED" in
  false) ;;
  true)
    # The publisher's signer (load_signer) needs the mounted file, the kid
    # and the pinned public key; without any of them the route would answer
    # 503 signer-unavailable for as long as the revision serves.
    if [ -z "$ROUTING_SNAPSHOT_KEY_FILE" ] || [ -z "$ROUTING_SNAPSHOT_KID" ] ||
       [[ ! "$ROUTING_SNAPSHOT_PUBLIC_KEY" =~ ^[A-Za-z0-9_-]{43}$ ]]; then
      echo "refusing rollout: edge policy publishing signs with the routing snapshot key, which is not mounted with its kid and public key" >&2
      exit 1
    fi
    ;;
  *)
    echo "refusing rollout: edge policy publishing must be true or false" >&2
    exit 1
    ;;
esac

# Uses OPTIONAL_SECRET_NAMES read once before the deploy mutex above.
add_secret_env_if_exists() {
  local env_name="$1"
  local secret_name="$2"
  if grep -Fxq -- "$secret_name" <<<"$OPTIONAL_SECRET_NAMES"; then
    SECRET_ENVS+=("${env_name}=${secret_name}:latest")
  else
    # gcloud --update-secrets preserves old bindings. Explicit removal keeps
    # a deleted optional secret from making an otherwise healthy revision
    # unroutable in regions that still carry the stale environment entry.
    REMOVE_SECRET_ENVS+=("${env_name}")
  fi
}
# Carrier credentials for /v1/notify. Optional bindings: if the secrets are
# absent the notify channels report themselves unconfigured rather than the
# revision failing to start, which is the right failure for a feature nobody
# has enabled yet.
add_secret_env_if_exists "TR_TELNYX_API_KEY" "trustedrouter-telnyx-api-key"
add_secret_env_if_exists "TR_VERIFF_API_KEY" "trustedrouter-veriff-api-key"
add_secret_env_if_exists \
  "TR_VERIFF_SHARED_SECRET_KEY" \
  "trustedrouter-veriff-shared-secret-key"
# Cloudflare Turnstile secret for the wallet email-verification human check.
# Bound through the optional helper, so a deploy never fails on it; read
# through the runtime account's project-level secret accessor role. Needed
# while TR_TURNSTILE_MODE below is enforce: without it the service refuses
# to start, so the deploy's readiness gate catches a missing secret.
add_secret_env_if_exists "TR_TURNSTILE_SECRET_KEY" "trustedrouter-turnstile-secret"
add_secret_env_if_exists "TR_TWILIO_ACCOUNT_SID" "trustedrouter-twilio-account-sid"
add_secret_env_if_exists "TR_TWILIO_API_KEY_SID" "trustedrouter-twilio-api-key-sid"
add_secret_env_if_exists "TR_TWILIO_API_KEY_SECRET" "trustedrouter-twilio-api-key-secret"
add_secret_env_if_exists "TR_TWILIO_AUTH_TOKEN" "trustedrouter-twilio-auth-token"
add_secret_env_if_exists "ANTHROPIC_API_KEY" "trustedrouter-anthropic-api-key"
add_secret_env_if_exists "OPENAI_API_KEY" "trustedrouter-openai-api-key"
add_secret_env_if_exists "GEMINI_API_KEY" "trustedrouter-gemini-api-key"
add_secret_env_if_exists "CEREBRAS_API_KEY" "trustedrouter-cerebras-api-key"
add_secret_env_if_exists "DEEPSEEK_API_KEY" "trustedrouter-deepseek-api-key"
add_secret_env_if_exists "MISTRAL_API_KEY" "trustedrouter-mistral-api-key"
add_secret_env_if_exists "KIMI_API_KEY" "trustedrouter-kimi-api-key"
add_secret_env_if_exists "ZAI_API_KEY" "trustedrouter-zai-api-key"
add_secret_env_if_exists "TOGETHER_API_KEY" "trustedrouter-together-api-key"
add_secret_env_if_exists "FIREWORKS_API_KEY" "trustedrouter-fireworks-api-key"
add_secret_env_if_exists "DEEPINFRA_API_KEY" "trustedrouter-deepinfra-api-key"
# 2026-05 — six new backends.
add_secret_env_if_exists "GROK_API_KEY" "trustedrouter-grok-api-key"
add_secret_env_if_exists "NOVITA_API_KEY" "trustedrouter-novita-api-key"
add_secret_env_if_exists "PHALA_API_KEY" "trustedrouter-phala-api-key"
add_secret_env_if_exists "SILICON_FLOW_API_KEY" "trustedrouter-siliconflow-api-key"
add_secret_env_if_exists "TINFOIL_API_KEY" "trustedrouter-tinfoil-api-key"
add_secret_env_if_exists "VENICE_API_KEY" "trustedrouter-venice-api-key"
add_secret_env_if_exists "NEBIUS_API_KEY" "trustedrouter-nebius-api-key"
add_secret_env_if_exists "MINIMAX_API_KEY" "trustedrouter-minimax-api-key"
add_secret_env_if_exists "BASETEN_API_KEY" "trustedrouter-baseten-api-key"
add_secret_env_if_exists "TELNYX_API_KEY" "trustedrouter-telnyx-api-key"
add_secret_env_if_exists "THINKING_MACHINES_API_KEY" "trustedrouter-thinking-machines-api-key"
add_secret_env_if_exists "WAFER_API_KEY" "trustedrouter-wafer-api-key"
add_secret_env_if_exists "CRUSOE_API_KEY" "trustedrouter-crusoe-api-key"
add_secret_env_if_exists "MAKORA_API_KEY" "trustedrouter-makora-api-key"
add_secret_env_if_exists "ALIBABA_API_KEY" "trustedrouter-alibaba-api-key"
add_secret_env_if_exists "ENGY_API_KEY" "trustedrouter-engy-api-key"
add_secret_env_if_exists "ZERO_G_API_KEY" "trustedrouter-zero-g-api-key"
add_secret_env_if_exists "TR_SYNTHETIC_MONITOR_API_KEY" "trustedrouter-synthetic-monitor-api-key"
add_secret_env_if_exists "TR_STAGE_D_PROBE_API_KEY" "trustedrouter-stage-d-probe-api-key"
# HOME side of lazy key federation: peers present this token to
# /v1/internal/federation/resolve-key and get identity + limits, never
# credits and never key material. Setting it is what turns federation
# serving ON for this plane (unset = 403 for every peer).
add_secret_env_if_exists "TR_FEDERATION_PEER_TOKEN" "trustedrouter-federation-peer-token"
add_secret_env_if_exists "TR_OPERATOR_TOKEN" "trustedrouter-operator-token"
# HOME side of deferred settlement: the per-peer token map
# ("plane=token,plane=token"). Which token authenticated IS the source
# plane's identity; the request body never carries it. Setting this is what
# turns /v1/internal/federation/apply-usage serving ON (unset = 403).
add_secret_env_if_exists \
  "TR_FEDERATION_SETTLEMENT_INBOUND_TOKENS" \
  "trustedrouter-federation-settlement-inbound-tokens"
add_secret_env_if_exists "TR_GOOGLE_CLIENT_ID" "trustedrouter-google-client-id"
add_secret_env_if_exists "TR_GOOGLE_CLIENT_SECRET" "trustedrouter-google-client-secret"
add_secret_env_if_exists \
  "TR_GOOGLE_ALIAS_CREDENTIALS_JSON" \
  "trustedrouter-google-alias-credentials-json"
add_secret_env_if_exists "TR_GITHUB_CLIENT_ID" "trustedrouter-github-client-id"
add_secret_env_if_exists "TR_GITHUB_CLIENT_SECRET" "trustedrouter-github-client-secret"
add_secret_env_if_exists \
  "TR_GITHUB_ALIAS_CREDENTIALS_JSON" \
  "trustedrouter-github-alias-credentials-json"
# SES email credentials only; not used for AWS hosting or failover.
add_secret_env_if_exists "TR_AWS_ACCESS_KEY_ID" "trustedrouter-aws-access-key-id"
add_secret_env_if_exists "TR_AWS_SECRET_ACCESS_KEY" "trustedrouter-aws-secret-access-key"
add_secret_env_if_exists "TR_PAYPAL_CLIENT_ID" "trustedrouter-paypal-client-id"
add_secret_env_if_exists "TR_PAYPAL_CLIENT_SECRET" "trustedrouter-paypal-client-secret"
add_secret_env_if_exists "TR_PAYPAL_WEBHOOK_ID" "trustedrouter-paypal-webhook-id"
# Enterprise requests to the Twenty CRM: docs/enterprise-requests-crm.md. No
# process holds the key while this is false.
TR_TWENTY_ENTERPRISE_ENABLED=false
case "$TR_TWENTY_ENTERPRISE_ENABLED" in
  true) add_secret_env_if_exists "TR_TWENTY_API_KEY" "trustedrouter-twenty-api-key" ;;
  *) REMOVE_SECRET_ENVS+=("TR_TWENTY_API_KEY") ;;
esac
add_secret_env_if_exists "TR_ROUTABLE_API_TOKEN" "trustedrouter-routable-api-token"
add_secret_env_if_exists \
  "TR_ROUTABLE_WEBHOOK_SECRET" "trustedrouter-routable-webhook-secret"
add_secret_env_if_exists "TR_ROUTABLE_COMPANY_ID" "trustedrouter-routable-company-id"
add_secret_env_if_exists \
  "TR_ROUTABLE_TEAM_MEMBER_ID" "trustedrouter-routable-team-member-id"
add_secret_env_if_exists \
  "TR_ROUTABLE_WITHDRAW_FROM_ACCOUNT_ID" \
  "trustedrouter-routable-withdraw-from-account-id"
add_secret_env_if_exists "TR_ADYEN_API_KEY" "trustedrouter-adyen-test-api-key"
add_secret_env_if_exists "TR_ADYEN_CLIENT_KEY" "trustedrouter-adyen-test-client-key"
add_secret_env_if_exists "TR_ADYEN_HMAC_KEY" "trustedrouter-adyen-test-hmac-key"
add_secret_env_if_exists \
  "TR_ADYEN_REFERENCE_KEY" "trustedrouter-adyen-test-reference-key"
add_secret_env_if_exists "AXIOM_API_TOKEN" "trustedrouter-axiom-api-token"
add_secret_env_if_exists "TR_ATHENA_WORKER_PROMPT" "trustedrouter-athena-worker-prompt-v1"
add_secret_env_if_exists \
  "TR_PROVIDER_ANALYTICS_CLICKHOUSE_PASSWORD" \
  "trustedrouter-clickhouse-provider-read-password"
add_secret_env_if_exists \
  "TR_OPERATIONAL_ANALYTICS_CLICKHOUSE_PASSWORD" \
  "trustedrouter-clickhouse-control-read-password"
add_secret_env_if_exists \
  "TR_OPERATIONAL_ANALYTICS_CLICKHOUSE_WRITE_PASSWORD" \
  "trustedrouter-clickhouse-ops-ingest-password"
UPDATE_SECRETS="$(IFS=,; echo "${SECRET_ENVS[*]}")"
REMOVE_SECRETS_ARGS=()
if [ "${#REMOVE_SECRET_ENVS[@]}" -gt 0 ]; then
  REMOVE_SECRETS_ARGS=(--remove-secrets "$(IFS=,; echo "${REMOVE_SECRET_ENVS[*]}")")
fi

REQUEST_RECORD_WRITE_MODE="${TR_REQUEST_RECORD_WRITE_MODE:-}"
if [ -z "$REQUEST_RECORD_WRITE_MODE" ]; then
  REQUEST_RECORD_WRITE_MODE="$(
    gc run services describe "$SERVICE" \
      --region="$TR_PRIMARY_REGION" \
      --format=json 2>/dev/null \
      | jq -r '
          [
            .spec.template.spec.containers[0].env[]?
            | select(.name == "TR_REQUEST_RECORD_WRITE_MODE")
            | .value
          ][0] // empty
        ' || true
  )"
fi
case "$REQUEST_RECORD_WRITE_MODE" in
  legacy|typed) ;;
  *)
    log "refusing rollout: cannot determine TR_REQUEST_RECORD_WRITE_MODE; set it explicitly"
    exit 1
    ;;
esac

# Bigtable analytics are retired (2026-09-28, step 3 of the Bigtable
# retirement): every revision this script creates reads analytics from
# ClickHouse alone and mirrors nothing to Bigtable. The live revision's
# values are not consulted for these three settings; an explicit request for
# the old backend, another read mode or mirror writes refuses.
STORAGE_BACKEND=spanner-clickhouse
case "${TR_STORAGE_BACKEND:-spanner-clickhouse}" in
  spanner-clickhouse) ;;
  *)
    log "refusing rollout: TR_STORAGE_BACKEND=${TR_STORAGE_BACKEND} is retired; every revision runs spanner-clickhouse"
    exit 1
    ;;
esac

LIVE_GENERATION_RECORDS_ENABLED="$(
  gc run services describe "$SERVICE" \
    --region="$TR_PRIMARY_REGION" \
    --format=json 2>/dev/null \
    | jq -r '
        [
          .spec.template.spec.containers[0].env[]?
          | select(.name == "TR_GENERATION_RECORDS_ENABLED")
          | .value
        ][0] // empty
      ' || true
)"
GENERATION_RECORDS_ENABLED="${TR_GENERATION_RECORDS_ENABLED:-${LIVE_GENERATION_RECORDS_ENABLED:-true}}"
case "$GENERATION_RECORDS_ENABLED" in
  true|false) ;;
  *)
    log "refusing rollout: TR_GENERATION_RECORDS_ENABLED must be true or false"
    exit 1
    ;;
esac
# spanner-clickhouse needs typed generation records: nothing else carries a
# generation to ClickHouse once Bigtable is gone.
case "$GENERATION_RECORDS_ENABLED:$REQUEST_RECORD_WRITE_MODE" in
  true:typed) ;;
  *)
    log "refusing rollout: spanner-clickhouse requires TR_GENERATION_RECORDS_ENABLED=true and typed request records"
    exit 1
    ;;
esac
if [ "$GENERATION_RECORDS_ENABLED" = "true" ]; then
  generation_table_count="$(gc spanner databases execute-sql "$SPANNER_DATABASE_ID" \
    --instance="$SPANNER_INSTANCE_ID" \
    --sql="SELECT COUNT(*) FROM INFORMATION_SCHEMA.TABLES WHERE table_name='tr_generation'" \
    --format='value(rows[0])')"
  if [ "${generation_table_count:-0}" != "1" ]; then
    log "refusing rollout: tr_generation is missing; run migrate_generation_records.sh --apply"
    exit 1
  fi
fi

# Sticky operator values are preserved from the one revision receiving 100% of
# primary traffic, never the latest candidate or service template: both still
# point at a rejected revision after rollback. Only an exact missing-service
# response represents a fresh environment; every other control-plane read error
# aborts the rollout.
PRIMARY_REVISION_FRESH=false
PRIMARY_REVISION_JSON=""
if PRIMARY_REVISION_JSON="$(active_revision_json "$TR_PRIMARY_REGION" true)"; then
  :
else
  primary_revision_status=$?
  if [ "$primary_revision_status" -eq 3 ]; then
    PRIMARY_REVISION_FRESH=true
  else
    exit "$primary_revision_status"
  fi
fi

read_primary_revision_env() {
  local name="$1"
  local default_value="${2:-}"
  if [ "$PRIMARY_REVISION_FRESH" = "true" ]; then
    printf '%s\n' "$default_value"
    return 0
  fi
  revision_env "$PRIMARY_REVISION_JSON" "$name" "$default_value"
}

# Pin the image to its digest before any revision is created.
resolve_image_digest

# Readers go through the private three-replica ClickHouse load balancer first,
# then to each replica directly. The read clients move to the next URL only
# when a connection cannot be opened or the endpoint answers 502, 503 or 504
# (src/trusted_router/clickhouse_endpoints.py; G2 in
# docs/design/clickhouse-high-availability.md). Every tr-clickhouse-N is a
# replica of the cluster's single shard, so any of them can answer any read;
# revisit this list if the cluster is ever sharded. Replicas are listed in
# reverse name order so the writer host, tr-clickhouse-1, is the last resort.
# A failed or empty lookup fails the rollout: the former fallback to node 1's
# address turned any transient lookup error into a release whose every reader
# was pinned to one replica. Set TR_PROVIDER_ANALYTICS_CLICKHOUSE_URL to
# override deliberately.
PROVIDER_ANALYTICS_CLICKHOUSE_URL="${TR_PROVIDER_ANALYTICS_CLICKHOUSE_URL:-}"
if [ -z "$PROVIDER_ANALYTICS_CLICKHOUSE_URL" ]; then
  if ! clickhouse_ilb_ip="$(gc compute addresses describe tr-clickhouse-ilb \
      --region=us-central1 --format='value(address)')" || [ -z "$clickhouse_ilb_ip" ]; then
    echo "ERROR: cannot resolve the ClickHouse load balancer address tr-clickhouse-ilb;" \
      "set TR_PROVIDER_ANALYTICS_CLICKHOUSE_URL to override" >&2
    exit 1
  fi
  if ! clickhouse_replica_ips="$(gc compute instances list \
      --filter='name~^tr-clickhouse-[0-9]+$' --sort-by='~name' \
      --format='value(networkInterfaces[0].networkIP)')" || [ -z "$clickhouse_replica_ips" ]; then
    echo "ERROR: cannot list the ClickHouse replicas tr-clickhouse-N;" \
      "set TR_PROVIDER_ANALYTICS_CLICKHOUSE_URL to override" >&2
    exit 1
  fi
  PROVIDER_ANALYTICS_CLICKHOUSE_URL="http://${clickhouse_ilb_ip}:8123"
  while IFS= read -r clickhouse_replica_ip; do
    if [[ ! "$clickhouse_replica_ip" =~ ^10\.[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}$ ]]; then
      echo "ERROR: unexpected ClickHouse replica address '${clickhouse_replica_ip}';" \
        "set TR_PROVIDER_ANALYTICS_CLICKHOUSE_URL to override" >&2
      exit 1
    fi
    PROVIDER_ANALYTICS_CLICKHOUSE_URL+=",http://${clickhouse_replica_ip}:8123"
  done <<<"$clickhouse_replica_ips"
fi

# Preserve the account pin from the serving revision across ordinary releases.
# The explicit trust setup rollout resolves it through the same helper as the jobs.
if [ -z "${TR_TRUST_STRIPE_ACCOUNT_ID}" ]; then
  TR_TRUST_STRIPE_ACCOUNT_ID="$(read_primary_revision_env TR_TRUST_STRIPE_ACCOUNT_ID "")"
fi
if [ "${TR_TRUST_JOBS_DEPLOY}" = "1" ]; then
  require_trust_stripe_account_id
fi

# Preserve a live registration brake. Only the GCP issuer opts into new
# wallet accounts; a previously explicit false must survive later releases.
NEW_SIGNUPS_ENABLED="$(read_primary_revision_env TR_NEW_SIGNUPS_ENABLED true)"
WALLET_SIGNUP_ENABLED="$(read_primary_revision_env TR_WALLET_SIGNUP_ENABLED true)"
for gate in "$NEW_SIGNUPS_ENABLED" "$WALLET_SIGNUP_ENABLED"; do
  case "$gate" in true|false) ;; *) echo "Invalid registration gate" >&2; exit 1 ;; esac
done

# Never collapse public traffic into the shared missing-header bucket. Check
# both the normal and terminal backends before creating even a staged revision.
LB_BACKEND_SERVICE="${LB_BACKEND_SERVICE:-trusted-router-control-backend}"
for backend in "$LB_BACKEND_SERVICE" trusted-router-control-terminal-c1-backend; do
  if ! gc compute backend-services describe "$backend" --global --format=json | python3 -c '
import json, sys

backend = json.load(sys.stdin)
values = [
    value.strip()
    for header in backend.get("customRequestHeaders", [])
    for name, _, value in [header.partition(":")]
    if name.strip().casefold() == "x-trustedrouter-client-ip"
]
if (backend.get("loadBalancingScheme") != "EXTERNAL_MANAGED"
        or backend.get("securityPolicy", "").split("/")[-1] != "trusted-router-legacy-edge"
        or values != ["{client_ip_address}"]):
    raise SystemExit("missing external load balancer, expected policy or client IP overwrite")
'; then
    echo "ERROR: cannot verify ingress limiter identity on ${backend}" >&2
    exit 1
  fi
done

ENV_VARS=(
  "TR_RESALE_ENABLED=false"
  "TR_RESALE_FEE_BPS=500"
  "TR_RESERVED_TOKENS_CHECKOUT_ENABLED=true"
  "TR_GIFT_CARD_SALES_ENABLED=true"
  "TR_JUICE_DESIGNS_ENABLED=1"
  "TR_RESERVED_TOKENS_MAX_LOTS_PER_CHECKOUT=100"
  # The approved customer discount: must equal APPROVED_DISCOUNT_BPS in
  # src/trusted_router/services/reserved_tokens.py (tests hold them equal).
  "TR_RESERVED_TOKENS_DISCOUNT_BPS=1000"
  "TR_RESERVED_TOKENS_EXCHANGE_FEE_BPS=10"
  # PR3 binary deploys OFF. Migration and reviewed cohort evidence precede enable.
  "TR_SPECULATIVE_PROVIDER_SHADOW_ENABLED=false"
  'TR_SPECULATION_SHADOW_WORKSPACES=[]'
  'TR_SPECULATION_SHADOW_ROUTES=[]'
  'TR_SPECULATION_SHADOW_IMAGES=[]'
  "TR_ENVIRONMENT=production"
  "TR_SERVICE_SURFACE=combined"
  "TR_NEW_SIGNUPS_ENABLED=${NEW_SIGNUPS_ENABLED}"
  "TR_WALLET_SIGNUP_ENABLED=${WALLET_SIGNUP_ENABLED}"
  "TR_WORKSPACE_ORIGIN_PEER_CHECKS_ENABLED=true"
  "TR_WORKSPACE_ORIGIN_CONTROLS_ENABLED=true"
  "TR_ALLOW_DEPLOYED_COMBINED_SURFACE=${ALLOW_DEPLOYED_COMBINED_SURFACE}"
  "TR_RATE_LIMIT_ENABLED=true"
  "TR_RATE_LIMIT_CLIENT_IP_MODE=ingress_edge_header"
  "TR_RATE_LIMIT_IP_PER_WINDOW=2400"
  "TR_RATE_LIMIT_KEY_PER_WINDOW=2400"
  "TR_RATE_LIMIT_INTERNAL_PER_WINDOW=12000"
  "TR_SETTLE_PER_KEY_INFLIGHT_LIMIT=16"
  # One workspace's synchronous authorizes, settles and refunds on its single
  # credit row take turns inside each process, settles first, instead of
  # piling up in Spanner and aborting each other (docs/spanner-reliability.md,
  # "One workspace on one credit row"). It delays when a transaction starts,
  # by at most a quarter of the deadline the transaction already has and
  # inside it, and nothing else. A literal, so no revision inherits it; 0 is
  # the way back.
  "TR_WORKSPACE_BILLING_GATE_WIDTH=1"
  "TR_GATEWAY_AUTHORIZE_RESERVE_BACKPRESSURE=true"
  "TR_RELEASE=${RELEASE_ID}"
  "TR_SOURCE_REVISION=${SOURCE_REVISION}"
  # Request-based Cloud Run CPU can pause background coroutines. The scheduled
  # synthetic job invokes /internal/synthetic/remediate instead.
  "TR_REMEDIATOR_IN_PROCESS_ENABLED=false"
  "TR_ENABLE_LIVE_PROVIDERS=false"
  "TR_API_BASE_URL=https://api.trustedrouter.com/v1"
  "TR_TRUSTED_DOMAIN=trustedrouter.com"
  "TR_TRUSTED_DOMAIN_ALIASES=allyrouter.com,uptimerouter.com"
  "TR_STORAGE_BACKEND=${STORAGE_BACKEND}"
  # The signup credit and the Stripe/PayPal fee uplift are not set here: every
  # cloud and surface runs the Settings defaults in src/trusted_router/config.py
  # (signup_trial_credit_microdollars, from money.py's
  # DEFAULT_SIGNUP_CREDIT_MICRODOLLARS, and
  # stripe_paypal_fee_multiplier_basis_points). Change a money value there, once.
  # Primary issuer campaign is enabled; disable through a code rollout if needed.
  "TR_SOCIAL_REWARDS_ENABLED=true"
  "TR_SOCIAL_REWARDS_PLANE_ID=gcp-primary"
  "TR_SOCIAL_REWARDS_ISSUER_ID=gcp-primary"
  "TR_SOCIAL_REWARDS_YOUTUBE_URL=https://www.youtube.com/@NYTokenExchange"
  "TR_GCP_PROJECT_ID=${PROJECT_ID}"
  # Owner notifications. The identifiers here are not secrets — the numbers are
  # public and the ids name resources, not authorise them — so they live in
  # plain env alongside the credentials in Secret Manager.
  #
  # Telnyx voice needs BOTH ids: the account id is the ORGANISATION id from
  # /v2/whoami (the connection id and application id both 404 there), and the
  # application id is what carries the outbound voice profile. Missing either
  # one is a 422 or a 403 on every call.
  "TR_NOTIFY_ENABLED=true"
  "TR_NOTIFY_SMS_AVAILABLE=false"
  # Identity verification and the custom-model verification gate are a PAIR
  # and must flip together: enabling the gate without a reachable Veriff
  # would 403 every custom-model create/edit with an unsatisfiable
  # "identity_verified" — a silent lockout, not a boot failure. Activated
  # 2026-08-16 once trustedrouter-veriff-{api-key,shared-secret-key} existed
  # in Secret Manager (the deploy SA reads them via add_secret_env_if_exists
  # above; it cannot create them). The config validator refuses
  # TR_VERIFF_ENABLED=true without both secrets, so a rollout that lost them
  # fails loud at boot rather than serving broken. To go dark again, set BOTH
  # back to false in one commit.
  "TR_VERIFF_ENABLED=true"
  "TR_CUSTOM_MODELS_REQUIRE_VERIFICATION=true"
  # User-provided models serve from here. The half that made this unsafe —
  # settle/refund of the synthetic user-model endpoint, and the exactly-once
  # payout — shipped in #608, and the attested enclave that dispatches them
  # shipped in quill-cloud-proxy 7925a4f. Registration, probing and the public
  # section always worked; this is the switch that lets the gateway AUTHORIZE
  # and route to one. Off again = the gateway 404s user-model ids; in-flight
  # holds still settle, because settle does not read this flag.
  "TR_USER_MODELS_DISPATCH_ENABLED=false"
  "TR_VERIFF_BASE_URL=https://stationapi.veriff.com"
  # Turnstile human check on wallet email-verification requests. The widget
  # (managed mode) and its secret, trustedrouter-turnstile-secret, exist; the
  # site key is public. Enforced: scripted wallet accounts were using the
  # code-request routes to probe which disposable domains receive mail.
  # Setting this back to off removes the widget and the check.
  # Enforce without both keys refuses to start.
  "TR_TURNSTILE_MODE=enforce"
  "TR_TURNSTILE_SITE_KEY=0x4AAAAAAGdYmybjI4WSNJeh"
  "TR_TELNYX_FROM_NUMBER=+17869471547"
  "TR_TELNYX_TEXML_ACCOUNT_ID=1eea716a-02e0-4d4f-96fa-36d1f556edca"
  "TR_TELNYX_TEXML_APPLICATION_ID=3026758434193146987"
  # The 10DLC-registered sender. SMS defaults to Twilio because registration is
  # per carrier and Telnyx is not registered — it rejects US SMS outright.
  "TR_TWILIO_FROM_NUMBER=+15055313623"
  "TR_SPANNER_INSTANCE_ID=${SPANNER_INSTANCE_ID}"
  "TR_SPANNER_DATABASE_ID=${SPANNER_DATABASE_ID}"
  "TR_GENERATION_RECORDS_ENABLED=${GENERATION_RECORDS_ENABLED}"
  "TR_BYOK_KMS_KEY_NAME=${BYOK_KMS_KEY_NAME}"
  "TR_GOOGLE_DATA_MANAGER_KMS_KEY_NAME=${GOOGLE_ADS_KMS_KEY_NAME}"
  "TR_REGIONS=${TR_REGIONS}"
  "TR_PRIMARY_REGION=${TR_PRIMARY_REGION}"
  "TR_SPANNER_POOL_SIZE=${TR_SPANNER_POOL_SIZE}"
  "VERTEX_PROJECT_ID=${PROJECT_ID}"
  "VERTEX_LOCATION=${REGION}"
  "TR_TRUST_GCP_SOURCE_COMMIT=${TRUST_SOURCE_COMMIT}"
  "TR_TRUST_GCP_IMAGE_REFERENCE=${TRUST_IMAGE_REFERENCE}"
  "TR_TRUST_GCP_IMAGE_DIGEST=${TRUST_IMAGE_DIGEST}"
  "TR_TRUST_GCP_RELEASE_URL=${TRUST_FILE_URL}"
  "TR_TRUST_GCP_RELEASE_FALLBACK_URLS=https://raw.githubusercontent.com/Lore-Hex/quill-cloud-proxy/main/trust-page/gcp-release.json"
  # AWS and Azure measurements are NOT injected here any more. Each plane
  # publishes its own record, produced from a live attestation by
  # quill-cloud-proxy's tools/capture-plane-measurements.py, and the control
  # plane mirrors it from the URL below. Pinning them here made this one
  # GCP-region rollout script the authority for what three independent planes
  # were running — one place to falsify, one place to fail, and one more value
  # to remember to update on every enclave rebuild.
  "TR_TRUST_AWS_RELEASE_URL=https://trust.trustedrouter.com/trust/aws-release.json"
  "TR_TRUST_AZURE_RELEASE_URL=https://trust.trustedrouter.com/trust/azure-release.json"
  "TR_GOOGLE_OAUTH_REDIRECT_URL=https://trustedrouter.com/google_oauth_callback"
  "TR_GITHUB_OAUTH_REDIRECT_URL=https://trustedrouter.com/github_oauth_callback"
  "TR_SIWE_DOMAIN=trustedrouter.com"
  "TR_AWS_REGION=us-east-1" # SES region only; hosted compute is GCP-only.
  # Each sender profile sends from its own authenticated subdomain
  # (infra/ses_auth.tf, infra/ses_notices.tf), never the bare domain. Account
  # and form mail carries a Reply-To of TR_SUPPORT_EMAIL; verification codes
  # and address-in-use notices send from auth, apart from everything else.
  "TR_SES_FROM_EMAIL=hello@account.trustedrouter.com"
  "TR_SES_FROM_NAME=TrustedRouter"
  "TR_SES_CONFIGURATION_SET=trustedrouter-account"
  "TR_SES_AUTH_FROM_EMAIL=verify@auth.trustedrouter.com"
  "TR_SES_AUTH_FROM_NAME=TrustedRouter"
  "TR_SES_AUTH_CONFIGURATION_SET=trustedrouter-auth"
  "TR_SES_ALERT_FROM_EMAIL=alerts@alerts.trustedrouter.com"
  "TR_SES_ALERT_FROM_NAME=TrustedRouter Alerts"
  "TR_SES_ALERT_CONFIGURATION_SET=trustedrouter-alerts"
  "TR_SES_NOTICES_FROM_EMAIL=notices@notices.trustedrouter.com"
  "TR_SES_NOTICES_FROM_NAME=TrustedRouter"
  "TR_SES_NOTICES_CONFIGURATION_SET=trustedrouter-notices"
  # Reputation brake: keep optional activation nudges off until SES class-level
  # telemetry has a clean observation window. Login and verification email are
  # unaffected because they are sent synchronously by their auth routes.
  "TR_ACTIVATION_REMINDER_INTERVAL_SECONDS=0"
  # Customer delivery starts in preview: one operator email per UTC day when
  # an announced retirement affects workspaces. Switch to send after review.
  "TR_RETIREMENT_NOTICES_MODE=preview"
  "TR_SUPPORT_EMAIL=help@trustedrouter.com"
  # Adyen ships dark. Activating checkout is an intentional one-line release
  # after the merchant, HMAC webhook, and test-payment canary are green.
  "TR_ADYEN_ENABLED=false"
  "TR_ADYEN_ENVIRONMENT=test"
  "TR_ADYEN_MERCHANT_ACCOUNT=TrustedRouterUS"
  "TR_ADYEN_CHECKOUT_API_VERSION=72"
  "TR_ADYEN_WEB_VERSION=6.41.0"
  # Replace these zeros with the signed Adyen commercial terms before launch.
  "TR_ADYEN_CARD_FEE_BASIS_POINTS=0"
  "TR_ADYEN_CARD_FEE_FIXED_CENTS=0"
  # Creator payouts stay dark until the Routable account, funding account,
  # signed webhook, and production canary are all configured. The optional
  # secrets above make activation a reviewed one-line release.
  "TR_ROUTABLE_ENABLED=false"
  "TR_TWENTY_ENTERPRISE_ENABLED=${TR_TWENTY_ENTERPRISE_ENABLED}"
  "TR_ROUTABLE_API_BASE_URL=https://api.routable.com"
  "TR_CHECKOUT_CARD_FEE_MINIMUM_CENTS=80"
  # Stripe Link on/off checkout test (plain Stripe PaymentMethodConfiguration
  # id and 0-100 workspace percentage). Both default off so a routine rollout
  # leaves Link enabled unless overridden at deploy time.
  "TR_STRIPE_NO_LINK_PAYMENT_METHOD_CONFIGURATION=${TR_STRIPE_NO_LINK_PAYMENT_METHOD_CONFIGURATION:-}"
  "TR_STRIPE_NO_LINK_TEST_PERCENT=${TR_STRIPE_NO_LINK_TEST_PERCENT:-0}"
  # Axiom log shipping. Token comes from Secret Manager via the
  # add_secret_env_if_exists block above; dataset name is plain config.
  # Empty AXIOM_API_TOKEN at runtime → handler is not registered (graceful no-op).
  "TR_AXIOM_DATASET=trusted-router-logs"
  "TR_AXIOM_URL=https://eu-central-1.aws.edge.axiom.co"
  # Durable settle outbox (docs/design/durable-settle-outbox.md §5.4, §8):
  # every gateway settle/refund durably records its frozen intent BEFORE the
  # inline finalize, and /internal/gateway/settle-outbox/drain recovers any
  # that were lost so the reaper never free-releases a completed request.
  # DDL applied 2026-07-04 (migrate_typed_counters.sh); reaper guard armed.
  # Flipped 2026-07-04 with the operator's authorization. Remove to revert: the
  # flag-off settle path is byte-identical.
  "TR_SETTLE_OUTBOX_ENABLED=true"
  # A contended one-commit settle defers to the drain instead of finalizing
  # inline on the same hot rows (docs/design/durable-settle-outbox.md §7).
  # A literal, so no revision inherits it; false is the way back.
  "TR_SETTLE_CONTENTION_DEFERS_TO_DRAIN=true"
  "TR_SETTLE_OUTBOX_FAST_DRAIN_ENABLED=false"
  "TR_SETTLE_OUTBOX_POLL_INTERVAL_SECONDS=300"
  "TR_SETTLE_OUTBOX_HEALTH_PUBLISH_INTERVAL_SECONDS=2"
  "TR_SETTLE_OUTBOX_CLAIM_BATCH=500"
  "TR_SETTLE_OUTBOX_WORKER_CONCURRENCY=1"
  "TR_SETTLE_OUTBOX_LEASE_SECONDS=300"
  "TR_SETTLE_OUTBOX_PASS_BUDGET_SECONDS=240"
  # Stage D decision 70 books snapshot usage of reaped authorizations instead
  # of discarding it. This waited for the usage heartbeat in all three GCP
  # regions: live as of 2026-09-09 21:35Z (proxy #317 + #325), heartbeat_seq = 1
  # proven in us-central1, europe-west4 and us-east4. Rollback: edit true to false.
  "TR_REAP_SNAPSHOT_BOOKING_ENABLED=true"
  # Provider benchmark events use their own best-effort durable queue. Tenant
  # activity is different: its operational outbox insert is part of the typed
  # settlement transaction, so a charge and its delivery intent cannot split.
  # ClickHouse remains asynchronous and never participates in inference.
  "TR_ANALYTICS_OUTBOX_ENABLED=true"
  "TR_OPERATIONAL_ANALYTICS_OUTBOX_ENABLED=true"
  # Client-observed reliability beacons (docs/client-telemetry.md §4): SDKs
  # POST content-free per-request outcomes + exact minute counters to
  # /v1/client-events; one operational-outbox row per batch; the ClickHouse
  # node fans it out (DDL 008 applied on all replicas 2026-08-16, ingester
  # quarantines poison rows, rollup timer live). Flipped 2026-08-17 per the
  # approved plan after the local 200 POST/s x 64 KB smoke (all 202, p99 134
  # ms) and R-PR4's canary probe + corroborated alerts landed. Off = the route
  # answers 202 + `x-tr-telemetry: off` + pause 86400 before reading a body,
  # so removing this line stops every SDK within one flush.
  "TR_CLIENT_EVENTS_ENABLED=true"
  # Private provider operations portal. Direct VPC egress below reaches this
  # RFC1918 address; ClickHouse has no public IP and the credential is a
  # SELECT-only account scoped to the benchmark table.
  "TR_PROVIDER_ANALYTICS_CLICKHOUSE_URL=${PROVIDER_ANALYTICS_CLICKHOUSE_URL}"
  "TR_PROVIDER_ANALYTICS_CLICKHOUSE_USER=tr_provider_read"
  "TR_PROVIDER_ANALYTICS_CLICKHOUSE_DATABASE=tr"
  "TR_PROVIDER_ANALYTICS_CLICKHOUSE_TABLE=provider_benchmark_samples"
  "TR_OPERATIONAL_ANALYTICS_CLICKHOUSE_URL=${PROVIDER_ANALYTICS_CLICKHOUSE_URL}"
  "TR_OPERATIONAL_ANALYTICS_CLICKHOUSE_USER=tr_control_read"
  "TR_OPERATIONAL_ANALYTICS_CLICKHOUSE_DATABASE=tr"
  # 2026-08-26: the direct sink is RETIRED from deploys until it is reworked.
  # It failed twice in one day — first silently (Cloud Run direct VPC egress
  # cannot reliably reach the passthrough ILB at the operational ClickHouse
  # URL; delivery stopped with zero errors and the status page read healthy
  # while ~3.5h of telemetry dropped), then loudly after the #853 logging fix
  # exposed every flush failing HTTP 403. Each deploy also silently overwrote
  # the operator's live outbox revert, re-breaking prod telemetry mid-release.
  # The outbox drain's ~25% idle Spanner cost is accepted until a re-cutover
  # that (a) targets a supported endpoint (instance IPs, an internal
  # Application LB, or PSC — never a passthrough ILB forwarding rule),
  # (b) is verified FROM the Cloud Run runtime rather than by hairpin from a
  # ClickHouse VM, and (c) ships after the direct-mode freshness fields from
  # #853 are live so a dead sink can never again read as healthy.
  "TR_OPERATIONAL_ANALYTICS_SINK=outbox"
  "TR_OPERATIONAL_ANALYTICS_CLICKHOUSE_WRITE_USER=tr_ops_ingest"
  # The first expand deployment defaults to legacy. After an explicit typed
  # cutover, preserve the primary region's live mode on later deploys unless an
  # operator overrides it. This prevents routine rollouts from reopening the
  # unbounded generic write path.
  "TR_REQUEST_RECORD_WRITE_MODE=${REQUEST_RECORD_WRITE_MODE}"
  "TR_STAGE_D_HEARTBEAT_ENABLED=true"
  # Re-enabled 2026-09-06 after decision 77's four preconditions landed:
  # signed accepted-digest policy with a durable Spanner watermark (plane gcp,
  # sequence 873), naming the running enclave digest
  # sha256:cf91973741331833afed5fb47a55f39b8d748000d26d5b6c8298ac0b5c97a0ff;
  # boot-bound eligibility that fails open to the synchronous path; streaming
  # roll gates; and the staged cohort. Settings.stage_d_eligibility_enabled
  # stays False so only a deployed router is in the cohort. The enclave still
  # heartbeats only where QUILL_USAGE_HEARTBEAT=on, which rolls region by region
  # after this lands.
  "TR_STAGE_D_ELIGIBILITY_ENABLED=true"
  # Decision 77 (d): an empty list puts every workspace in the Stage D cohort.
  # Heartbeat has been live in all three regions since 2026-09-09 21:35Z.
  # Merge precondition: wait for a clean day of heartbeat on the secondaries;
  # hold this change even when CI is green until that precondition is met.
  # Rollback: restore the two pilot IDs below and redeploy:
  # 45819281-0ce9-4811-a0cd-c660ab3a116d,91d7810e-93b2-4c37-b1bd-ba9227585416
  "TR_STAGE_D_PILOT_WORKSPACE_IDS="
  # The fast path's pilot (docs/design/fast-admission-pilot.md): its
  # explicit set lives in fastpath_lists.sh and is empty since WS2, when all
  # mode below took its place. Rollback: TR_FASTPATH_PILOT_ENABLED=false.
  "TR_FASTPATH_PILOT_WORKSPACES=${TR_FASTPATH_PILOT_WORKSPACES}"
  "TR_FASTPATH_PILOT_ENABLED=true"
  # All mode (docs/design/fast-admission-widening.md sections 9 and 11, PR
  # 5): every workspace the switch enables but the exclude list, instead of
  # the list above, which must then be empty. A literal, so no revision
  # inherits it. On since WS2 (2026-11-09), with every node pinned on PR 3
  # and its edge policy installing. The way back for one workspace is
  # `fastpathctl disable`, or the exclude list; for all of them false here,
  # which with the list above empty leaves the pilot nobody. The exclude
  # list lives in fastpath_lists.sh, shared with the enabler job.
  "TR_FASTPATH_PILOT_ALL=true"
  "TR_FASTPATH_PILOT_EXCLUDE=${TR_FASTPATH_PILOT_EXCLUDE}"
  # The regions whose own edge may admit, which each region's edge policy names
  # (docs/design/fast-admission-regions.md section 5 rule 7). us-east4 is here
  # before it has a node, and that lets nobody in by itself: no balancer leads to
  # an edge there, and its routers admit only once it is in the list of cells
  # below too. A literal, so no revision inherits it. The way back is
  # us-central1 alone, with its test.
  "TR_FASTPATH_PILOT_REGIONS=us-central1,us-east4"
  # Whose nodes every region's routers ask, and the settle drain with them
  # (docs/design/fast-admission-regions.md section 5 rule 7): each cell a region
  # and the range of its nodes' addresses. A node of a region that is not here is
  # asked by no router, from the day it is made. Without a list every serving node
  # is. A region joins here first, and the balancer sends to it
  # (local.fastpath_edge_regions, infra/fastpath_edge_backend.tf) once every
  # router and the settle drain have it. A literal, so no revision inherits it. The
  # way back is to revert the change that set it, with its test, and only while no
  # other region has a node.
  "TR_FASTPATH_CELLS=us-central1=10.128.0.0/20"
  # The 503 for headroom in leases (docs/design/fast-admission-widening.md
  # section 11, PR 7): a hold the balance covers but the headroom outside
  # the fast path's leases does not is answered 503 with Retry-After, not
  # 402. A literal, so no revision inherits it; false is the way back. On
  # since 2026-11-13, before the enabler admits balances near the floor
  # (section 8.2: the operator's $30 join balance), so a hold that meets a lease
  # holding the rest is retried, never refused.
  "TR_FASTPATH_LEASE_HEADROOM_503=true"
  # The fast path nodes' floor, in microdollars, for the 503 above: the
  # value of fastpath_floor in infra/fastpath.tf, and
  # tests/test_fastpath_lease_headroom_floor.py holds the two equal, so a
  # change of the nodes' floor changes this line with it. The 503 is
  # answered only for a workspace whose headroom, counting what its leases
  # hold, is at least this. Under it a node tops no lease up, a lease gives
  # back what it holds only when it closes, and the workspace can spend the
  # rest first, so a retry cannot help: the answer is the
  # insufficient-credits 402, as before the 503 existed. On 2026-11-21,
  # the day after the floor went from $20 to $2, a workspace within cents
  # of empty was answered the 503 for three minutes, until it bought
  # credit. Only which refusal is returned changes, never whether a
  # request is refused, so a node still on another floor is safe. A
  # literal, so no revision inherits it; 0 is the way back (every such
  # refusal the 503 again).
  "TR_FASTPATH_LEASE_HEADROOM_503_FLOOR_MICRO=2000000"
  # Which keys with spend windows the pilot covers, here and on the edge
  # through the edge policy (docs/design/fast-admission-e2-key-windows.md
  # section 5): off, alert, enforce. Enforce since 2026-11-28, on the operator's
  # decision to take section 8.3's gate before its count (section 8.3
  # records it). A literal, so no revision inherits it; off is the way
  # back.
  "TR_FASTPATH_PILOT_KEY_WINDOWS=enforce"
  # Whether the Go edge decides a budget_strict key with no limit
  # (docs/design/fast-admission-e2-strict-keys.md section 5): off, shadow,
  # enforce. Shadow from 2026-11-28; enforce since 2026-11-30, after the
  # product rule (#2902) deployed, on the operator's decision to take section
  # 6's gate before its count (section 6 records it). A literal, so no revision
  # inherits it; off is the way back.
  "TR_FASTPATH_PILOT_STRICT_KEYS=enforce"
  # Whether the Go edge answers a key with a lifetime cap that is not
  # budget_strict while it is far from the cap
  # (docs/design/fast-admission-e2-soft-caps.md section 5): off, shadow,
  # enforce. Shadow from 2026-12-04, once every node ran an edge release
  # that reads the member (98a89d9e, each node's running binary checked
  # against the pin). Enforce on the operator's decision of 2026-12-28, the
  # day section 6's gate was met, and from 2027-01-06 on: by then every chat
  # key made before python_admission_only existed has expired
  # (tests/test_fastpath_python_admission_only.py). A literal, so no
  # revision inherits it; off is the way back.
  "TR_FASTPATH_PILOT_SOFT_CAPS=enforce"
  # Streams on the lease (docs/design/fast-admission-streams.md section
  # 5.4): the pilot's switch, which moves only once increment 2b is pinned on
  # every owner and front door (docs/runbooks/fastpath-streams.md), and the
  # edge's own, which moves only after gate E. Literals, so no revision
  # inherits either; false is the way back. The pilot's switch is on for
  # gate P (2026-11-01): both nodes on 2b3f846f3, increment 3 in every
  # control plane region, snapshot booking on, the stream alerts enabled.
  # The edge's is on after gate P (2026-11-01: 1,109 leased streams settled,
  # none diverged or overdue) and gate E (2026-11-02: 3,830 streams compared
  # on the decide shadow, all agree_full), both nodes on b2d12a046
  # (increments 5 and 6, #2242).
  "TR_FASTPATH_PILOT_STREAMS=true"
  # "off" until every fast-path node runs a release that reads the members;
  # then "shadow" until the shadow shows agreement; then "on".
  # 2026-11-20 (the operator): "shadow". Both nodes run 5e3ebc8b7 since 23:40Z
  # (pinned by #2810), which reads the members. The policy now carries
  # async_settle.decide_route, so a node composes a hosted decide
  # authorize, async-v1 shape included, for the shadow to compare, and
  # still passes it to Python (hosted_decide.off).
  # A chat model on route decide that asks for async-v1 is answered with
  # the additions Python gives, where the edge answered false-only.
  # Way back: "off".
  # 2026-11-21 (the operator): "on". The policy also carries
  # fastpath_edge_hosted_decide, so a node answers a hosted decide
  # authorize itself, with Python's rows, hold and answer, and with the
  # async-v1 additions when the call asks for them. Every other gate at the
  # edge still applies, and anything outside the exact hosted shape (another
  # spelling of the model, another route, a models list) still passes to
  # Python. Way back: "shadow" (compose and pass) or "off".
  "TR_FASTPATH_EDGE_HOSTED_DECIDE=on"
  "TR_FASTPATH_EDGE_STREAMS=true"
  # A stream's ceiling beside its hold (docs/design/fast-admission-streams.md
  # section 12.4, PR 4): a stream whose reservation is below its estimate is
  # leased with the estimate as its ceiling, here and on the edge through the
  # edge policy, instead of passing over as stream.hold. A literal, so no
  # revision inherits it; false is the way back. It moves only once every
  # node runs the release that reads the policy member (a node from before
  # refuses the whole policy) and PR 3's release runs on every owner, front
  # door and auditor (docs/runbooks/fastpath-streams.md). On (#2417): every
  # node runs bd4398c21 (#2410), which reads the member and contains PR 3,
  # and the serving control plane release contains #2337.
  "TR_FASTPATH_STREAM_CEILING=true"
  # A leased stream's heartbeat sends its token counts and endpoint. On since
  # every node runs 8e2c7e611 (#3586), which keeps them and gives them back with
  # a reap: the release before it drops them, and any older one refuses the
  # heartbeat. Way back: revert #3592 and deploy, before any node goes back.
  "TR_FASTPATH_HEARTBEAT_FIELDS=true"
  # Step 9 of docs/design/fast-admission-terminals.md: a leased stream's
  # heartbeat asks its owner what it holds (Tell), and a heartbeat the row
  # refused by one of the owner's rules is put to the owner to judge and not
  # keep (Check), so the two can be compared (docs/runbooks/fastpath-deploy.md,
  # "Comparing the owner's heartbeat rules with the row's"). An accepted
  # heartbeat is answered as before; a Check is one more call to the owner,
  # so the refusal it follows can wait up to the call's whole budget
  # (fastpath_front_door_timeout_seconds, 1.5 s). It needs
  # TR_FASTPATH_HEARTBEAT_FIELDS above. On once every node and the load
  # generator run 0be5c34b0 (#3717) or later, which take both members: an older
  # node refuses them. Way back: TR_FASTPATH_MARKED_HEARTBEATS below goes off
  # first (a router refuses to start with it on and this off); then false here
  # and in the tests that hold it (tests/test_fastpath_streams_cohort.py,
  # tests/test_fastpath_lists.py) together, deployed in every region, before
  # any node goes back below 0be5c34b0.
  "TR_FASTPATH_HEARTBEAT_RULES=true"
  # A leased settle sends its full record and where it came from, which the
  # record comparer holds to the rows Python writes (step 7 of
  # docs/design/fast-admission-terminals.md, section 8). It settles as it did:
  # nothing writes a row from the record. On since every node and the load
  # generator run f09be9f6d (#3695), which takes both; an older front door
  # refuses the settle. The settle drain copies it when it is deployed next.
  # Way back: false here and in the test that holds this line
  # (tests/test_fastpath_full_record.py), and the drain deployed again, before any
  # node goes back (docs/runbooks/fastpath-deploy.md, "Turning the full record on").
  "TR_FASTPATH_FULL_RECORD=true"
  # Step 8 of the same design: the lease's auditor writes the rows of a settle
  # that was marked when it was admitted, and the control plane makes the checks
  # that follow it (refills, budget emails, milestones). Both are on before
  # anything is marked, and mark nothing themselves. The drain copies them, as
  # above. They need every node on the release that docs/runbooks/fastpath-deploy.md
  # names ("Marking settles"), which also has the way back: the marks go first,
  # then the wait, then these.
  "TR_FASTPATH_MARKED_SETTLES=true"
  "TR_FASTPATH_SETTLE_FOLLOWUPS=true"
  "TR_FASTPATH_SETTLE_MARK_WORKSPACES=${TR_FASTPATH_SETTLE_MARK_WORKSPACES}"
  "TR_FASTPATH_SETTLE_MARK_PERCENT=${TR_FASTPATH_SETTLE_MARK_PERCENT}"
  # Step 12 of the same design: leased streams of the workspaces that the
  # heartbeat mark lists name carry the second mark at admission, but for the
  # hundredth held back at step 12 (and step 8's own held-back hundredth,
  # which has neither mark), so their heartbeats live in the lease instead of
  # the row; Python sends X-TR-Heartbeat-Refusal-By on heartbeat
  # refusals, and second-marked reservations expire past the longest stream.
  # On before anything is second-marked, and marks nobody itself. It waits for every
  # node and the load generator to run the release with step 12's readers
  # (fastpath_heartbeat_mark_workspaces and fastpath_heartbeat_mark_percent in
  # the edge policy, and SettleOf.Endpoint on /v1/settle; f2d71bb2e, #3802, or
  # later), for TR_FASTPATH_HEARTBEAT_RULES above, and for
  # TR_FASTPATH_MARKED_SETTLES above. Only trusted-router reads these three
  # settings. The way back is a runbook's (docs/runbooks/fastpath-deploy.md,
  # "Stopping heartbeat marks, and going back"): the marks go first, then the
  # lease census and the wait for every second-marked stream (up to 2 h 20 min);
  # then step 14's percent below is 0 and the heartbeat route at weight 0, before
  # this literal and TR_FASTPATH_EDGE_HEARTBEATS below, which needs it, are false,
  # here and in the tests that hold them. A router refuses to start with one of
  # them off and what needs it still on.
  "TR_FASTPATH_MARKED_HEARTBEATS=true"
  "TR_FASTPATH_HEARTBEAT_MARK_WORKSPACES=${TR_FASTPATH_HEARTBEAT_MARK_WORKSPACES}"
  "TR_FASTPATH_HEARTBEAT_MARK_PERCENT=${TR_FASTPATH_HEARTBEAT_MARK_PERCENT}"
  # Step 17 (docs/design/fast-admission-not-streaming.md): leased non-streaming
  # chat and responses requests of this share of workspaces freeze their
  # candidates' prices on the row and take lease_mark="settle" (all but step
  # 17's hundredth). Requires TR_FASTPATH_SETTLE_MARK_PERCENT=100; off at 0.
  "TR_FASTPATH_NOT_STREAMING_PERCENT=${TR_FASTPATH_NOT_STREAMING_PERCENT}"
  # Step 15 (docs/design/fast-admission-messages.md): leased /v1/messages
  # requests (streaming and non-streaming) of this share of workspaces freeze
  # their candidates' prices on the row, get tickets when asked, and take
  # lease_mark="settle" (all but step 15's hundredth). Requires
  # TR_FASTPATH_SETTLE_MARK_PERCENT=100; off at 0.
  "TR_FASTPATH_MESSAGES_PERCENT=${TR_FASTPATH_MESSAGES_PERCENT}"
  # Step 10 of the same design: the routers publish fastpath_edge_settles in the
  # signed edge policy, so the edge prices a marked async-v1 settle beside Python
  # and compares the two. On once every node and the load generator run f2d71bb2e
  # (#3802), whose policy reader knows the member: an older node refuses the
  # whole policy. Way back, before any node goes back
  # (docs/runbooks/fastpath-deploy.md, "Raising the settle route weight", step
  # 6): step 11's percent below at 0 first, then the route at weight 0, then
  # false here and in tests/test_fastpath_lists.py together, deployed in every
  # region until no older revision is left.
  "TR_FASTPATH_EDGE_SETTLES=true"
  # Step 11: of this share of the workspaces the edge answers a marked settle by
  # itself, once the lease's owner has given it the win. One in a hundred of
  # those stays Python's, and is compared. A size is changed here and in
  # tests/test_fastpath_lists.py together. The way back is "0", with the answers of
  # steps 17 and 15 below "false" in the same change (no router starts with one on
  # and this below 100), deployed to every region; should the edge's own 5xx roll
  # that deploy back, the settle route goes to weight 0 first
  # (docs/runbooks/fastpath-deploy.md, "Answering settles", "To stop").
  "TR_FASTPATH_EDGE_SETTLE_PERCENT=100"
  # Step 17 (docs/design/fast-admission-not-streaming.md): the edge answers the
  # marked settles of requests that do not stream where step 11 answers streams
  # (requires TR_FASTPATH_EDGE_SETTLES=true and TR_FASTPATH_EDGE_SETTLE_PERCENT=100),
  # and leaves a hundredth of them to Python and compares it. Changed here and in
  # tests/test_fastpath_lists.py together. The way back is "false", deployed to
  # every region; should the edge's own 5xx roll that deploy back, the settle route
  # goes to weight 0 first (docs/runbooks/fastpath-deploy.md, "Requests that do not
  # stream", "To stop").
  "TR_FASTPATH_EDGE_SETTLE_NOT_STREAMING=true"
  # Step 15 (docs/design/fast-admission-messages.md): the edge answers the marked
  # settles of /v1/messages, whether the request streams or not, where step 11
  # answers streams (requires TR_FASTPATH_EDGE_SETTLES=true and
  # TR_FASTPATH_EDGE_SETTLE_PERCENT=100), and leaves a hundredth of them to Python
  # and compares it. Changed here and in tests/test_fastpath_lists.py together. The
  # way back is "false", deployed to every region; should the edge's own 5xx roll
  # that deploy back, the settle route goes to weight 0 first
  # (docs/runbooks/fastpath-deploy.md, "Claude-style requests (/v1/messages)",
  # "Stopping and release floors").
  "TR_FASTPATH_EDGE_SETTLE_MESSAGES=true"
  # Step 13 of the same design: the routers publish fastpath_edge_heartbeats in
  # the signed edge policy, so the edge checks and prices a second-marked
  # heartbeat beside Python and compares the two. It is sent none until the
  # heartbeat route has a weight. Every node has to run a release whose policy
  # reader knows the member and whose lines the gate reads, as the one that
  # infra/fastpath.tf pins is; one from before 91fa09273 refuses the whole
  # policy. Way back, before any node goes back past that one
  # (docs/runbooks/fastpath-deploy.md, "Raising the heartbeat route weight", step
  # 5): step 14's percent below at 0 first, then the route at weight 0, then false
  # here, in tests/test_fastpath_lists.py and in
  # tests/test_fastpath_answering_heartbeats_runbook.py together, deployed in
  # every region until no older revision is left.
  "TR_FASTPATH_EDGE_HEARTBEATS=true"
  # Step 14: of this share of the workspaces the edge answers a second-marked
  # heartbeat by itself, once the lease's owner has given its verdict. The
  # heartbeats of one stream in a hundred of those stay Python's, and are
  # compared. A size is changed here and in tests/test_fastpath_lists.py
  # together. The way back is "0", deployed to every region; should the edge's
  # own 5xx roll that deploy back, the heartbeat route goes to weight 0 first
  # (docs/runbooks/fastpath-deploy.md, "Answering heartbeats", "To stop").
  "TR_FASTPATH_EDGE_HEARTBEAT_PERCENT=100"
  # Arms the authorize-time billing-pause gate (trust_eligibility
  # .billing_paused_tx) on both the typed and legacy paths. The name predates
  # the spend-lease pilot's removal (2026-09); Settings keeps it False so only
  # a deployed router is armed. Rollback is the reverse one-line edit.
  "TR_SPEND_LEASE_TRUST_ELIGIBILITY_ENABLED=true"
  "TR_TRUST_STRIPE_ACCOUNT_ID=${TR_TRUST_STRIPE_ACCOUNT_ID}"
  "TR_TRUST_QUALIFYING_PROVIDERS=stripe,x402"
  "TR_TRUST_RECONCILE_INTERVAL_SECONDS=900"
  "TR_TRUST_RECONCILE_MAX_AGE_SECONDS=3600"
  "TR_HEARTBEAT_GRACE_SECONDS=${TR_HEARTBEAT_GRACE_SECONDS:-300}"
  "TR_SPEND_LEASE_ACCEPTED_GCP_IMAGE_DIGESTS="
  # Runbook step 8: the staged pins below govern admission and protection.
  # Keep these literals authoritative; never inherit them from an old revision.
  # Reserved, always empty: the settlement shadow that read these two was
  # removed on 2026-12-25, but both are members of the signed edge policy that
  # every serving node reads strictly.
  "TR_ASYNC_SETTLE_SHADOW_POLICY="
  "TR_ASYNC_SETTLE_SHADOW_WORKSPACES="
  # R3: turned on for the customer pilot, after the probe drain measurement,
  # single crash trial and rollback rehearsal; every workspace since
  # 2026-11-10 (below). Apply on R1 protection, retain worker drain.
  # With admission on, the edge passes an async-v1 authorize of a workspace
  # admission covers to Python unless edge tickets cover the workspace or,
  # with the leased switch, the edge leases the request itself off the
  # overlap list (both below).
  "TR_ASYNC_SETTLE_ENABLED=true"
  "TR_ASYNC_SETTLE_PROTECTION=true"
  # 2026-11-02: read ahead; preserve synchronous admission freshness limits.
  "TR_ASYNC_SETTLE_ADMISSION_REFRESH_ENABLED=true"
  # 2026-11-03: accept async handoffs in memory; a crash may lose queued settles (the operator)
  "TR_ASYNC_SETTLE_HANDOFF_MODE=memory"
  # 2026-11-10: every workspace (the operator; docs/design/fast-admission-widening.md
  # section 9.1). The async pilot set is empty, which in all mode admits each
  # workspace but the reserved list below. The pilot cap stays per workspace.
  # The way back is this one pin: name the operator workspace here again. The
  # R3 pilot set, as this line read before 2026-11-10, had the probe's too. That
  # one is on the reserved list below since 2026-12-25, and the settings refuse
  # to start with it here.
  "TR_ASYNC_SETTLE_PILOT_WORKSPACES="
  # Async settle takes no request the fast path takes (G15 section 4.5). With
  # the pilot set empty the rule is per request: Python's own answer to an
  # authorization the edge leased carries no ticket unless its workspace is
  # listed here (a request edge tickets cover is ticketed through the
  # sign-only route instead, further below). The operator
  # workspace was in both pilots (R3) and keeps its async settles. With a
  # named pilot set, all mode refuses to start with a pilot workspace on
  # neither this list nor TR_FASTPATH_PILOT_EXCLUDE.
  "TR_ASYNC_SETTLE_FASTPATH_OVERLAP_WORKSPACES=45819281-0ce9-4811-a0cd-c660ab3a116d"
  # The workspaces the edge keeps answering async-v1 authorizes for while the
  # pilot set is empty (at most 32; all mode only; ignored under a named pilot
  # set): the enabler's include list (fastpath_lists.sh) less the overlap list
  # above. They stay outside async admission and are published as the edge
  # policy's excluded member. For every other workspace Python is the only
  # ticket signer. With edge tickets (below) the edge answers the async-v1
  # authorize and asks Python's sign-only route for the ticket. Without
  # them, and with the leased switch (TR_FASTPATH_EDGE_ASYNC_LEASED, further
  # below), the edge answers a request it leases itself with no ticket,
  # but for the overlap list's, which pass to Python; with neither, every
  # such authorize passes to Python.
  "TR_ASYNC_SETTLE_FASTPATH_RESERVED_WORKSPACES=84cbb802-e054-486a-9226-e3cda4a799fb,8b682b96-d8ef-4631-b0ee-bbf41816f1f8,162e441a-5d13-414f-92bd-7c6cd805faa3"
  # Edge tickets (docs/design/fast-admission-e2-g15-async.md, the edge
  # tickets section): for the workspaces named here the edge answers the
  # async-v1 authorize itself and asks Python's sign-only route for the
  # ticket while its own commit is in flight. Python publishes the policy's
  # edge_tickets member only with this set, and a node release before
  # d23591a1f refuses a policy carrying it, so this is set only once every
  # node runs that release or a later one (infra/fastpath.tf). The operator
  # workspace from 2026-11-13; every workspace from 2026-11-14 (the operator): "*"
  # covers each workspace async admission takes, so the reserved list above
  # keeps the edge's own answers without a ticket. A ticket that is late or
  # fails is not spliced, and the enclave settles that request synchronously.
  # The way back is this one pin: the operator workspace alone, or emptied.
  "TR_FASTPATH_EDGE_ASYNC_TICKET_WORKSPACES=*"
  "TR_ASYNC_SETTLE_PILOT_CAP_MICRO=5000000"
  # October 31: new async-v1 acceptance only where the 500 ms durable handoff
  # was measured to fit (accepted handoffs: us-central1 at most 92 ms, us-east4
  # at most 292 ms). From europe-west4 the enqueue's batch DML and commit are
  # about five serial round trips to the US leader, so every attempt timed out
  # (05:29Z-05:41Z, 0 of 19 accepted). The 50 ms rollback floor is shorter
  # than one round trip, and the stranded row locks (7-10 s of lock wait on
  # those authorizations' rows) turned the retries and the legacy fallback
  # into 2 s 503s and 8 s settles. Other regions answer
  # sync_required("unsupported_cohort") before opening a transaction. Add a
  # region only with measured handoff percentiles.
  "TR_ASYNC_SETTLE_ACCEPT_REGIONS=us-central1,us-east4"
  # 2026-11-20 (the operator): hosted typed-decision calls negotiate async
  # settlement as chat does. On only now that every region runs a release
  # with decide async support: an older release answers 400 to a decide
  # envelope, and the enclave does not fall back from that answer. The way
  # back is this one pin, set to false: accepted rows keep draining and the
  # snapshot-sync retry keeps its frozen price (docs/runbook.md, "Decide
  # async settlement").
  "TR_ASYNC_SETTLE_DECIDE_ROUTE=true"
  # Step 17 (docs/design/fast-admission-not-streaming.md, section 5): a chat,
  # responses or messages request with an image can get a ticket as one without
  # an image can. Only while the marks of requests that do not stream are at
  # every workspace (TR_FASTPATH_NOT_STREAMING_PERCENT="100"): a settle with a
  # ticket and no mark costs Python more commits than one on the older wire.
  # Changed here and in tests/test_fastpath_lists.py together. The way back is
  # "false", deployed to every region: tickets already given keep settling
  # (docs/runbooks/fastpath-deploy.md, "Then images" and "To stop").
  "TR_ASYNC_SETTLE_IMAGE_INPUT=true"
  # docs/design/async-settle-activity.md, "The order", step 3: an answer with a
  # ticket says that its async settle may have an `activity`, the request's app,
  # client and times, so that its analytics row has what one of the older wire
  # has. Only while every router and every node that serves reads one: a node of
  # an older release takes no ticket from such an answer, and its requests settle
  # on the older wire. The way back is "false" here and in
  # tests/test_edge_policy_new_members.py, deployed to every region: no request
  # authorized after it has one, and the settles on their way keep theirs. Before
  # an older release follows it, the design's wait.
  "TR_ASYNC_SETTLE_ACTIVITY=true"
  # Purpose signer, design runbook step 2 and the 2026-10-09 decisions: the key
  # file is the Secret Manager mount declared in SECRET_ENVS, pinned as a literal
  # so no revision inherits a path. kid/issuer/audience are the public identity
  # of that key and of the enclave keyring; epoch 1 records that authority is
  # provisioned. The shadow binding is signed by this same signer, so without it
  # no evaluable shadow sample can exist.
  "TR_ASYNC_SETTLE_TICKET_PRIVATE_KEY_FILE=/secrets/async-settle/ticket.pem"
  "TR_ASYNC_SETTLE_TICKET_KID=tr-async-settle-2026-10a"
  "TR_ASYNC_SETTLE_TICKET_ISSUER=https://api.trustedrouter.com"
  "TR_ASYNC_SETTLE_TICKET_AUDIENCE=router-settlement"
  "TR_ASYNC_SETTLE_AUTHORITY_EPOCH=1"
  "TR_ASYNC_SETTLE_NEGOTIATION_REGIONS=us-central1,us-west1,us-east4,europe-west4"
  # Gate at authorize: 500 ms handoff budget; central p50/p99 64/103 ms,
  # east p50/p90/p99 257/308/487 ms. Europe: 139 unknown, 93 rejected,
  # 126 settle 503s tripping the deploy billing gate. West settles via central.
  # 2026-11-04: those east and Europe numbers were Spanner commits made in
  # their own regions' routers. Every enclave's settle now lands in
  # us-central1 (terminal route, #2293), and the memory handoff (#2296)
  # answers before any Spanner work (router p50/p99 7/11 ms). us-east4 joins
  # first; Europe follows after an hour of measured us-east4 handoffs.
  # 2026-11-21 (the operator): Europe joins. us-east4 has negotiated since
  # 2026-11-04 with its settles accepted in us-central1. A europe-west4
  # enclave's handoff is one round trip to us-central1 in place of the
  # synchronous settle it makes there today. europe-west4's own router is
  # not in TR_ASYNC_SETTLE_ACCEPT_REGIONS above, so this value holds only
  # while the terminal route sends every settle to us-central1: before that
  # route is turned off, europe-west4 leaves this list and its tickets run
  # out (docs/runbooks/control-terminals-us-central1.md gives the order;
  # tests/test_async_settle_negotiation_regions.py fails with the route off
  # and europe-west4 still here). The way back is this one pin without
  # europe-west4: tickets already issued keep settling, and new Europe
  # authorizations get the synchronous answer.
  # E2 routing snapshot publication: the literals of the key block above.
  "TR_ROUTING_SNAPSHOT_PUBLISH_ENABLED=${ROUTING_SNAPSHOT_PUBLISH_ENABLED}"
  "TR_ROUTING_SNAPSHOT_PRIVATE_KEY_FILE=${ROUTING_SNAPSHOT_KEY_FILE}"
  "TR_ROUTING_SNAPSHOT_KID=${ROUTING_SNAPSHOT_KID}"
  "TR_ROUTING_SNAPSHOT_PUBLIC_KEY=${ROUTING_SNAPSHOT_PUBLIC_KEY}"
  # E2 edge policy publication: the literal of the block above.
  "TR_EDGE_POLICY_PUBLISH_ENABLED=${EDGE_POLICY_PUBLISH_ENABLED}"
  # The edge policy's async_settle.edge_decide: on since the I4 step of
  # docs/design/fast-admission-e2-g15-async.md section 6.2. It decides
  # nothing for a workspace whose decide row is off; false here is the
  # off switch of step 5. A literal, so no revision inherits it.
  "TR_FASTPATH_EDGE_DECIDE_ASYNC=true"
  # The edge policy's async_settle.edge_leased and overlap_workspaces
  # (docs/design/fast-admission-e2-g15-async.md, "Leased answers"): with it
  # true the edge answers an async-v1 authorize of a workspace async
  # admission covers when it leases the request itself, with the answer
  # Python gives a leased authorization (no ticket off the overlap list). A
  # node release from before the members refuses a policy carrying them, so
  # this turns true only once every node runs a release that reads them
  # (1732a7a89 on tr-fastpath-15 and -16, #2595). False is the way back. A
  # literal, so no revision inherits it.
  "TR_FASTPATH_EDGE_ASYNC_LEASED=true"
  # trusted_router.serve exits a process whose event loop has gone this many
  # seconds without a tick, after dumping every thread's stack. Safe only
  # because the deploy below keeps CPU allocated between requests
  # (--no-cpu-throttling); a throttled idle instance would see no ticks.
  "TR_LOOP_STALL_EXIT_SECONDS=30"
)
if [ "$POOL_DEPLOY_MODE" != "off" ]; then
  if [ "$POOL_DEPLOY_MODE" = "live" ]; then
    POOL_AUCTION_ENABLED="true"
  else
    POOL_AUCTION_ENABLED="false"
  fi
  ENV_VARS+=(
    "TR_AUCTION_ENABLED=${POOL_AUCTION_ENABLED}"
    "TR_AUCTION_DATABASE_URL=${POOL_DATABASE_URL}"
    "TR_AUCTION_DATABASE_AUTH=gcp-iam"
    "TR_AUCTION_DATABASE_CA_PEM=${POOL_DATABASE_CA_PEM}"
  )
  if [ -n "$POOL_SELLING_PROVIDERS" ]; then
    ENV_VARS+=("TR_AUCTION_SELLING_PROVIDERS=${POOL_SELLING_PROVIDERS}")
  fi
  if [ -n "$POOL_ALLOWED_WORKSPACES" ]; then
    ENV_VARS+=("TR_AUCTION_ALLOWED_WORKSPACES=${POOL_ALLOWED_WORKSPACES}")
  fi
  if [ "$POOL_DEPLOY_MODE" = "dark" ]; then
    log "Pool deploy: dark (settings passed, Pool closed)"
  elif [ -n "$POOL_ALLOWED_WORKSPACES" ]; then
    log "Pool deploy: live for ${POOL_ALLOWED_SUMMARY}"
  else
    log "Pool deploy: live for EVERY workspace"
  fi
  log "Pool deploy: selling on for ${POOL_SELLING_SUMMARY}"
fi
SET_ENV_VARS="$(IFS='|'; echo "^|^${ENV_VARS[*]}")"

prune_failed_revisions() {
  # `gcloud run deploy --no-traffic` waits for the LATEST revision on the
  # service to be Ready before returning success. If a previous deploy
  # left a NotReady revision (container failed to start, OOM during
  # startup probe, missing env, etc.) AND the latest revision is that
  # NotReady one, the new deploy gets misreported as failed even when
  # it successfully created a fresh revision behind the latest tag.
  #
  # Caught the hard way during the 2026-05-10 cutover: paypal.py was
  # uncommitted, an earlier deploy created revision 00131-zkk (Failed),
  # and every subsequent deploy returned "Revision 00131-zkk is not
  # ready" instead of failing-clean — leaving the operator to
  # manually `update-traffic` to the actually-healthy fresh revision.
  #
  # Fix: before deploying, find revisions whose Ready condition is
  # neither True nor pending and which currently have no traffic
  # routed (so they're safe to delete) and remove them. Idempotent;
  # no-op when everything is healthy.
  local target="$1"
  local serving
  serving=$(gc run services describe "$SERVICE" --region "$target" \
    --format='value(status.traffic[].revisionName)' 2>/dev/null \
    | tr ';' ' ')
  local failed_revs
  failed_revs=$(gc run revisions list --service "$SERVICE" --region "$target" \
    --format='value(metadata.name,status.conditions[0].status)' 2>/dev/null \
    | awk '$2 == "False" { print $1 }')
  for rev in $failed_revs; do
    # Skip if this NotReady revision is somehow still in the traffic
    # split — better to leave it and let the operator decide than risk
    # hitting a revision we deleted while live.
    case " $serving " in
      *" $rev "*) continue ;;
    esac
    log "  pruning failed revision ${rev} in ${target}"
    gc run revisions delete "$rev" --region "$target" --quiet >/dev/null 2>&1 \
      || log "  WARN: failed to prune ${rev}; will let gcloud's deploy step error if it cares"
  done
}

is_warm_region() {
  # Returns 0 if $1 is in TR_WARM_REGIONS, 1 otherwise. Cold regions
  # (not in TR_WARM_REGIONS) deploy with --min-instances=0 so they don't
  # pay for always-on capacity at idle. They serve local users with a
  # ~5-10s cold-start tax on the first request, but ~$0/mo when idle.
  local r="$1"
  case ",${TR_WARM_REGIONS}," in
    *",${r},"*) return 0 ;;
    *) return 1 ;;
  esac
}

cloud_run_min_instances_for_region() {
  local target="$1"
  local entry
  local region
  local count
  local entries=()
  IFS=',' read -ra entries <<<"$TR_CLOUD_RUN_MIN_INSTANCES_BY_REGION"
  for entry in "${entries[@]}"; do
    region="${entry%%=*}"
    count="${entry#*=}"
    if [ "$region" = "$target" ] && [[ "$count" =~ ^[0-9]+$ ]]; then
      printf '%s\n' "$count"
      return 0
    fi
  done
  if is_warm_region "$target"; then
    printf '1\n'
  else
    printf '0\n'
  fi
}

cloud_run_service_min_instances_for_region() {
  local target="$1"
  if [ -n "${TR_CLOUD_RUN_MIN_INSTANCES:-}" ]; then
    printf '%s\n' "$TR_CLOUD_RUN_MIN_INSTANCES"
  else
    cloud_run_min_instances_for_region "$target"
  fi
}

cloud_run_candidate_min_instances() {
  local service_min="$1"
  local prewarm_floor="${TR_CLOUD_RUN_PREWARM_MIN_INSTANCES:-2}"
  if [[ ! "$prewarm_floor" =~ ^[0-9]+$ ]]; then
    log "invalid TR_CLOUD_RUN_PREWARM_MIN_INSTANCES=${prewarm_floor}; using 2" >&2
    prewarm_floor=2
  fi
  if [ "$service_min" != "default" ] && [ "$prewarm_floor" -gt "$service_min" ]; then
    prewarm_floor="$service_min"
  fi
  printf '%s\n' "$prewarm_floor"
}

deploy_one_region() {
  local target="$1"
  local logfile="${2:-/dev/null}"
  deploy_mutex_assert || return 1
  # When TR_DEPLOY_NO_TRAFFIC=1 is set (the staged-traffic flow in the
  # GHA workflow), the new revision is created with 0% traffic. The
  # workflow then ramps it up via `gcloud run services update-traffic`
  # in 10% / 50% / 100% stages with synthetic checks between, so a bug
  # that breaks the new revision under real load is caught while most
  # traffic is still on the old revision.
  local traffic_arg=""
  if [ "${TR_DEPLOY_NO_TRAFFIC:-0}" = "1" ]; then
    traffic_arg="--no-traffic"
    log "deploying Cloud Run service ${SERVICE} to ${target} with --no-traffic (staged shift to follow)"
  else
    log "deploying Cloud Run service ${SERVICE} to ${target}"
  fi
  if [ "${TR_DEPLOY_NO_TRAFFIC:-0}" = "1" ]; then
    SERVICE="$SERVICE" PROJECT_ID="$PROJECT_ID" \
      bash "${SCRIPT_DIR}/normalize_staged_traffic.sh" "$target" \
      >>"$logfile" 2>&1
  fi
  prune_failed_revisions "$target" >>"$logfile" 2>&1 || true
  # A global override wins. Otherwise use the per-region service minimum;
  # unknown warm regions retain one instance and unknown cold regions scale to
  # zero.
  local min_instances
  min_instances="$(cloud_run_service_min_instances_for_region "$target")"
  local revision_min_instances="default"
  if [ "${TR_DEPLOY_NO_TRAFFIC:-0}" = "1" ]; then
    # Cloud Run revisions are immutable: clearing a temporary revision minimum
    # would create a second cold revision and recreate the 100% cutover stall.
    # The candidate therefore bakes a revision minimum, activated at 0% by the
    # probe tag below; effective capacity is max(service, revision), so
    # convergence is cost-neutral and rollback deactivates it.
    #
    # PRIMER, not full capacity (measured 2026-08-25): matching the service
    # minimum made `gcloud run deploy` WAIT for that many instances to go
    # Ready at warm time — us-east4 pins 8, and the parallel warm step ran
    # 7m37 instead of ~2m; the 100%-stall cost moved into the warm and grew.
    # A small primer absorbs the 10% step instantly, and the staged
    # 10/50/100 ramp itself gives Cloud Run scale time for the rest.
    # Never prime ABOVE the service minimum: a cold region (min 0/1) should
    # not pay for primer instances its steady state never runs.
    revision_min_instances="$(cloud_run_candidate_min_instances "$min_instances")"
    # CAVEAT (review F5): this bakes today's primer into the revision
    # forever — effective capacity is max(service, revision). With the primer
    # capped at min(2, service minimum), a later reduction of a region's
    # service minimum below the primer still needs a redeploy to fully take
    # effect, but the exposure is at most 2 instances. The max-not-sum
    # and tag-activation semantics are platform behavior asserted here, not
    # testable against stubs — verify billing once after the first prod run.
    log "capacity before ${target}: service min=${min_instances}; candidate revision min=${revision_min_instances}"
  fi
  # /chat and /synth stream through /chat-proxy/v1 for browser CORS.
  # Synth can legitimately take several model calls before final output, so
  # match the proxy's 300s upstream read timeout unless explicitly overridden.
  # Settlement and observation loops also run between requests. Allocate CPU
  # for the instance lifetime; minimum instances alone do not provide idle CPU.
  # Append serving identity per target; never inherit it from the caller or
  # primary revision. TR_PRIMARY_REGION still names the shared journal region.
  # /health has no storage/threadpool dependency, including in SIGTERM drain.
  # Its HTTP deadline still includes CPU scheduling and instrumentation: 9s
  # tolerates the tested 8s recoverable loop delays. Six failures at 10s give
  # a nominal 60s external backstop, beyond the 30s in-process watchdog.
  # A silent freeze exhausts probes in ~59-69s (phase dependent); replacement
  # startup is additional. Keep TCP startup unchanged. public_surface.sh,
  # internal_surface.sh and set_new_signups.sh carry this same policy.
  # --ingress: this call is what keeps each region at TR_CLOUD_RUN_INGRESS (see
  # the check near the top); the rollout reads it back once the deploys return.
  local -a deploy_prefix=()
  if [ "$POOL_DEPLOY_MODE" = "off" ]; then
    # When Pool is armed, keep raw output until pool_redact_text runs on the
    # whole region log below so exact Pool settings match before addresses are
    # masked.
    deploy_prefix=(redact_addresses --)
  fi
  if ${deploy_prefix[@]+"${deploy_prefix[@]}"} gc_router_revision run deploy "$SERVICE" \
      --region "$target" \
      --image "$IMAGE" \
      --allow-unauthenticated \
      --ingress "$TR_CLOUD_RUN_INGRESS" \
      --port 8080 \
      --liveness-probe 'httpGet.path=/health,httpGet.port=8080,initialDelaySeconds=0,periodSeconds=10,timeoutSeconds=9,failureThreshold=6' \
      --memory "${TR_CLOUD_RUN_MEMORY:-1Gi}" \
      --no-cpu-throttling \
      --concurrency "$TR_CLOUD_RUN_CONCURRENCY" \
      --min "$min_instances" \
      --min-instances "$revision_min_instances" \
      --max-instances "$TR_CLOUD_RUN_MAX_INSTANCES" \
      --timeout "${TR_CLOUD_RUN_TIMEOUT_SECONDS:-300}" \
      --network "${TR_CLOUD_RUN_NETWORK:-default}" \
      --subnet "${TR_CLOUD_RUN_SUBNET:-default}" \
      --network-tags tr-fastpath-client \
      --vpc-egress private-ranges-only \
      --set-env-vars "${SET_ENV_VARS}|TR_SERVING_REGION=${target}" \
      --update-secrets "$UPDATE_SECRETS" \
      "${REMOVE_SECRETS_ARGS[@]}" \
      ${traffic_arg} \
      --quiet >>"$logfile" 2>&1; then
    log "deploy succeeded: ${target}"
    return 0
  fi
  log "deploy FAILED: ${target} (see ${logfile})"
  return 1
}

# Fan deploys out in parallel across every control-plane region (the
# DEPLOY_TARGET_REGIONS below). NOT TR_REGIONS: that is the attested gateway
# inventory, and a gateway-only region such as us-west1 has no Cloud Run
# service to deploy. Each region's gcloud invocation runs in its own subshell
# so a slow image pull in one cold region doesn't block the warm regions.
# Cloud Run scales to zero in unused regions so the bill stays the same as a
# single-region deploy at idle.
log_dir="$(mktemp -d "${TMPDIR:-/tmp}/tr-deploy-XXXXXX")"
log "parallel deploy logs in ${log_dir}"

if ! gc artifacts docker images describe "$IMAGE" >/dev/null 2>&1; then
  echo "ERROR: image ${IMAGE} does not exist. Run scripts/deploy/image.sh before rollout." >&2
  exit 1
fi

DEPLOY_TARGET_REGIONS="${TR_DEPLOY_TARGET_REGIONS:-$TR_CONTROL_PLANE_REGIONS}"
IFS=',' read -ra _REGION_LIST <<<"$DEPLOY_TARGET_REGIONS"
TARGETS=()
for r in "${_REGION_LIST[@]}"; do
  [ -n "$r" ] && TARGETS+=("$r")
done
if [ "${TR_DEPLOY_ALL_REGIONS:-1}" != "1" ]; then
  TARGETS=("$REGION")
fi

# Full set of control-plane regions that SHOULD be in the LB (independent of
# what this deploy run targets). The detach-stale-NEG step below compares
# attached regions against this — NOT against TARGETS — so a narrow-target
# deploy (e.g. TR_DEPLOY_TARGET_REGIONS=us-central1) doesn't accidentally rip
# cold public-site regions out of the LB.
#
# Lost ~30s of trustedrouter.com 504s on 2026-05-10 from exactly this:
# a cold-region-only deploy detached all three warm-region NEGs from
# trusted-router-control-backend because the original loop compared
# against TARGETS (the cold subset) instead of the full control-plane region
# set. TR_REGIONS remains the attested API region set exposed to SDK callers.
IFS=',' read -ra _ALL_REGION_LIST <<<"$TR_CONTROL_PLANE_REGIONS"
ALL_REGIONS=()
for r in "${_ALL_REGION_LIST[@]}"; do
  [ -n "$r" ] && ALL_REGIONS+=("$r")
done

REGION_PIDS=()
REGION_LOGS=()
for fanout_region in "${TARGETS[@]}"; do
  region_log="${log_dir}/${fanout_region}.log"
  REGION_LOGS+=("$region_log")
  deploy_one_region "$fanout_region" "$region_log" &
  REGION_PIDS+=("$!")
done

deploy_failed=0
for idx in "${!TARGETS[@]}"; do
  fanout_region="${TARGETS[$idx]}"
  pid="${REGION_PIDS[$idx]}"
  if ! wait "$pid"; then
    deploy_failed=1
    log "deploy log for failed region ${fanout_region}:"
    if [ "$POOL_DEPLOY_MODE" != "off" ]; then
      # gcloud's error text can repeat a --set-env-vars argument: replace
      # Pool's database settings in the whole log before its last lines are
      # shown.
      { pool_redact_text "$(cat "${REGION_LOGS[$idx]}" 2>/dev/null || true)" "$SET_ENV_VARS"; echo; } | tail -20 | redact_addresses >&2 || true
    else
      tail -20 "${REGION_LOGS[$idx]}" 2>/dev/null | redact_addresses >&2 || true
    fi
  fi
done

if [ "$deploy_failed" -ne 0 ]; then
  echo "ERROR: at least one region's deploy failed; see logs in ${log_dir}" >&2
  exit 1
fi

# Read back the ingress the deploy calls set, before the warm or any traffic
# step reads it. A region left at another value is still reachable around the
# load balancer, so the rollout stops there instead of reporting success. The
# mutex is held here, and a failed rollout leaves its lease blocked (or, from
# break_glass_deploy.sh, exits before routing to the newest revision), so a
# read that fails is retried a bounded number of times. A read that succeeds
# and shows another value stops at once.
INGRESS_READBACK_ATTEMPTS=3
INGRESS_READBACK_RETRY_SECONDS=5
read_back_service_ingress() {
  local target="$1"
  local attempt=1
  local value
  until value="$(cloud_run_service_ingress "$SERVICE" "$target" "$PROJECT_ID")"; do
    if [ "$attempt" -ge "$INGRESS_READBACK_ATTEMPTS" ]; then
      return 1
    fi
    log "could not read Cloud Run ingress for ${SERVICE} in ${target} (attempt ${attempt}/${INGRESS_READBACK_ATTEMPTS}); retrying"
    sleep "$INGRESS_READBACK_RETRY_SECONDS" >/dev/null
    attempt=$((attempt + 1))
  done
  printf '%s\n' "$value"
}
for ingress_region in "${TARGETS[@]}"; do
  if ! region_ingress="$(read_back_service_ingress "$ingress_region")"; then
    echo "ERROR: could not read Cloud Run ingress for ${SERVICE} in ${ingress_region} after ${INGRESS_READBACK_ATTEMPTS} attempts" >&2
    exit 1
  fi
  if [ "$region_ingress" != "$TR_CLOUD_RUN_INGRESS" ]; then
    echo "ERROR: ${SERVICE} in ${ingress_region} has ingress ${region_ingress} after a deploy that set ${TR_CLOUD_RUN_INGRESS}" >&2
    exit 1
  fi
done

latest_ready_revision_for_region() {
  local target="$1"
  # `status.latestReadyRevisionName` can lag behind when a deploy reuses a
  # mutable tag or when we immediately force a nonce-only redeploy. Prefer the
  # newest revision from the revision list whose Ready condition is True.
  gc run revisions list --service "$SERVICE" --region "$target" \
    --limit=10 \
    --sort-by='~metadata.creationTimestamp' \
    --format='value(metadata.name,status.conditions[0].status)' 2>/dev/null \
    | awk '$2 == "True" { print $1; exit }'
}

warm_no_traffic_candidate() {
  local target="$1"
  local revision="$2"
  local min_instances="$3"
  local base_url
  local service_ingress

  # The tag mutation itself is traffic-free. Mark cleanup required before the
  # call because a failed reconciliation can still have applied the tag.
  WARM_PROBE_REGIONS+=("$target")
  WARM_PROBE_CLEANUP_REQUIRED=1
  log "assigning ${WARM_PROBE_TAG} to ${revision} during the no-traffic warm"
  cloud_run_probe_tag_reconcile \
    "$SERVICE" "$target" "$PROJECT_ID" "$WARM_PROBE_TAG" "$revision"
  if ! service_ingress="$(cloud_run_service_ingress \
      "$SERVICE" "$target" "$PROJECT_ID")"; then
    echo "ERROR: could not determine Cloud Run ingress for ${SERVICE} in ${target}" >&2
    return 1
  fi
  if [ "$service_ingress" = "all" ]; then
    base_url="$(cloud_run_probe_tagged_base_url \
      "$SERVICE" "$target" "$PROJECT_ID" "$WARM_PROBE_TAG" "$revision")"
    # Unreachable since 2026-11-16: every deploy above sets
    # TR_CLOUD_RUN_INGRESS and the rollout stops unless it reads that value
    # back, so the service never reads `all` here. A protected service
    # returns a Google platform 404 on this URL, which is why the capacity
    # check below is the path every region takes.
    curl -fsS --max-time 30 --retry 5 --retry-all-errors \
      "${base_url}/ready" >/dev/null
  else
    # The tag activates the revision minimum without assigning production
    # traffic. Verify both process readiness and the requested warm capacity
    # through the Cloud Run control plane. The staged LB watchdog below owns
    # HTTP validation once the candidate receives canary traffic.
    cloud_run_revision_capacity_ready \
      "$SERVICE" "$target" "$PROJECT_ID" "$revision" "$min_instances"
  fi
  log "capacity after ${target} warm: ${revision} ready at revision min=${min_instances}; service min unchanged"
}

if [ "${TR_DEPLOY_NO_TRAFFIC:-0}" = "1" ]; then
  for warm_target in "${TARGETS[@]}"; do
    warm_revision="$(latest_ready_revision_for_region "$warm_target")"
    if [ -z "$warm_revision" ]; then
      echo "ERROR: could not find warmed Ready revision for ${warm_target}" >&2
      exit 1
    fi
    if deploy_region_is_held "$warm_target"; then
      deploy_warn_region_held "$warm_target"
    else
      warm_service_min_instances="$(cloud_run_service_min_instances_for_region "$warm_target")"
      warm_min_instances="$(cloud_run_candidate_min_instances "$warm_service_min_instances")"
      warm_no_traffic_candidate \
        "$warm_target" "$warm_revision" "$warm_min_instances"
    fi
  done
fi

if [ "${TR_DEPLOY_NO_TRAFFIC:-0}" != "1" ]; then
  # Defense against a real 2026-06-05 rollout bug: Cloud Run created Ready
  # revisions in us-east4/europe-west4, but service traffic remained pinned
  # to older revisions, so prod served a mixed catalog. Make the intended
  # no-staging path explicit: after every successful regional deploy, route
  # 100% to the newest Ready revision in that region.
  for traffic_region in "${TARGETS[@]}"; do
    latest_rev="$(latest_ready_revision_for_region "$traffic_region")"
    if [ -z "$latest_rev" ]; then
      echo "ERROR: could not find newest Ready revision for ${traffic_region}" >&2
      exit 1
    fi
    log "routing ${traffic_region} traffic to newest Ready revision ${latest_rev}"
    redact_addresses --stderr gc run services update-traffic "$SERVICE" \
      --region="$traffic_region" \
      --to-revisions="${latest_rev}=100" \
      --quiet >/dev/null
  done
fi

log "Cloud Run URLs:"
for url_region in "${TARGETS[@]}"; do
  url="$(gc run services describe "$SERVICE" --region "$url_region" --format='value(status.url)' 2>/dev/null || true)"
  if [ -n "$url" ]; then
    printf '  %-28s %s\n' "$url_region" "$url" | redact_addresses || true
  fi
done

# ---------------------------------------------------------------------------
# Attach a Serverless NEG per region to the global LB backend service so
# trustedrouter.com routes to the nearest healthy region instead of always
# us-central1. The backend service was created out-of-band when the LB
# was first set up; this block discovers + reuses its existing config so
# we don't have to know LB topology upfront.
#
# Idempotent: skip-if-exists on every step (NEG create, backend add).
# Safe to re-run on every deploy.
# ---------------------------------------------------------------------------
LB_NEG_NAME="${LB_NEG_NAME:-trusted-router-control-neg}"

attach_region_to_lb() {
  local target="$1"
  if ! gc compute network-endpoint-groups describe "$LB_NEG_NAME" \
      --region "$target" >/dev/null 2>&1; then
    log "creating Serverless NEG ${LB_NEG_NAME} in ${target}"
    gc compute network-endpoint-groups create "$LB_NEG_NAME" \
      --region "$target" \
      --network-endpoint-type=serverless \
      --cloud-run-service="$SERVICE" \
      --quiet >/dev/null
  fi

  local already_attached
  already_attached="$(gc compute backend-services describe "$LB_BACKEND_SERVICE" \
    --global --format='value(backends[].group)' 2>/dev/null \
    | tr ';' '\n' \
    | grep -c "/regions/${target}/networkEndpointGroups/${LB_NEG_NAME}\$" || true)"
  if [ "$already_attached" = "0" ]; then
    log "attaching NEG ${LB_NEG_NAME} (${target}) to ${LB_BACKEND_SERVICE}"
    gc compute backend-services add-backend "$LB_BACKEND_SERVICE" \
      --global \
      --network-endpoint-group="$LB_NEG_NAME" \
      --network-endpoint-group-region="$target" \
      --quiet >/dev/null
  fi
}

if [ "${TR_DEPLOY_RECONCILE_LB:-1}" != "1" ]; then
  log "skipping shared load-balancer reconciliation for this regional rollout"
elif gc compute backend-services describe "$LB_BACKEND_SERVICE" --global >/dev/null 2>&1; then
  log "wiring Serverless NEGs to ${LB_BACKEND_SERVICE}"
  # Attach every control-plane region, not just this deploy's TARGETS, so the
  # LB always reflects the full intended public-site region set. Idempotent:
  # attach_region_to_lb no-ops on regions that are already attached. Without
  # this, a narrow-target deploy could leave a Cloud Run region outside LB
  # rotation.
  for fanout_region in "${ALL_REGIONS[@]}"; do
    attach_region_to_lb "$fanout_region" || log "WARN: NEG attach failed for ${fanout_region}"
  done
  existing_backend_regions="$(gc compute backend-services describe "$LB_BACKEND_SERVICE" \
    --global --format='value(backends[].group)' 2>/dev/null \
    | tr ';' '\n' \
    | sed -n 's#.*regions/\([^/]*\)/networkEndpointGroups/.*#\1#p' \
    | sort -u)"
  for attached_region in $existing_backend_regions; do
    # Compare against ALL_REGIONS (= TR_CONTROL_PLANE_REGIONS), not TARGETS.
    # TARGETS is just this deploy run's subset; detaching anything outside of
    # it would rip cold regions out of the LB when running a warm-only or
    # narrow-target deploy. We only want to detach regions that fell out of
    # TR_CONTROL_PLANE_REGIONS entirely.
    keep_region=0
    for full_region in "${ALL_REGIONS[@]}"; do
      if [ "$attached_region" = "$full_region" ]; then
        keep_region=1
        break
      fi
    done
    if [ "$keep_region" = "0" ]; then
      log "detaching stale NEG ${LB_NEG_NAME} (${attached_region}) from ${LB_BACKEND_SERVICE}"
      gc compute backend-services remove-backend "$LB_BACKEND_SERVICE" \
        --global \
        --network-endpoint-group="$LB_NEG_NAME" \
        --network-endpoint-group-region="$attached_region" \
        --quiet >/dev/null || log "WARN: stale NEG detach failed for ${attached_region}"
    fi
  done
  log "enabling origin-controlled Cloud CDN on ${LB_BACKEND_SERVICE}"
  gc compute backend-services update "$LB_BACKEND_SERVICE" \
    --global \
    --enable-cdn \
    --cache-mode=USE_ORIGIN_HEADERS \
    --cache-key-include-host \
    --cache-key-include-protocol \
    --cache-key-include-query-string \
    --cache-key-query-string-blacklist= \
    --compression-mode=AUTOMATIC \
    --serve-while-stale=86400 \
    --no-negative-caching \
    --quiet >/dev/null
else
  log "WARN: ${LB_BACKEND_SERVICE} not found; skipping NEG wiring"
fi

# ---------------------------------------------------------------------------
# HTTP -> HTTPS redirect on the public load balancer
# ---------------------------------------------------------------------------
# The HTTPS forwarding rule was created out-of-band when the LB was first
# set up. We add a parallel :80 stack here that 301-redirects every HTTP
# request to HTTPS, so visitors who type `http://trustedrouter.com` don't
# get a connection-reset blank page. Three resources, all idempotent:
# skip-if-exists guards make it safe to re-run on every deploy.
LB_HTTP_URL_MAP="${LB_HTTP_URL_MAP:-trusted-router-control-http-redirect}"
LB_HTTP_PROXY="${LB_HTTP_PROXY:-trusted-router-control-http-proxy}"
LB_HTTP_FORWARDING_RULE="${LB_HTTP_FORWARDING_RULE:-trusted-router-control-http}"
LB_HTTPS_FORWARDING_RULE="${LB_HTTPS_FORWARDING_RULE:-trusted-router-control-https}"

ensure_http_redirect_lb() {
  if ! gc compute url-maps describe "$LB_HTTP_URL_MAP" --global >/dev/null 2>&1; then
    log "creating HTTP-redirect URL map ${LB_HTTP_URL_MAP}"
    gc compute url-maps import "$LB_HTTP_URL_MAP" --global \
      --source=/dev/stdin --quiet <<YAML
name: ${LB_HTTP_URL_MAP}
defaultUrlRedirect:
  httpsRedirect: true
  redirectResponseCode: MOVED_PERMANENTLY_DEFAULT
  stripQuery: false
YAML
  fi

  if ! gc compute target-http-proxies describe "$LB_HTTP_PROXY" --global >/dev/null 2>&1; then
    log "creating HTTP target proxy ${LB_HTTP_PROXY}"
    gc compute target-http-proxies create "$LB_HTTP_PROXY" \
      --url-map="$LB_HTTP_URL_MAP" --global --quiet
  fi

  if ! gc compute forwarding-rules describe "$LB_HTTP_FORWARDING_RULE" --global >/dev/null 2>&1; then
    local lb_ip
    lb_ip="$(gc compute forwarding-rules describe "$LB_HTTPS_FORWARDING_RULE" \
      --global --format='value(IPAddress)' 2>/dev/null || true)"
    if [ -z "$lb_ip" ]; then
      log "WARN: HTTPS forwarding rule ${LB_HTTPS_FORWARDING_RULE} not found; skipping HTTP rule"
      return 0
    fi
    log "creating HTTP forwarding rule ${LB_HTTP_FORWARDING_RULE} on ${lb_ip}:80"
    gc compute forwarding-rules create "$LB_HTTP_FORWARDING_RULE" \
      --address="$lb_ip" \
      --target-http-proxy="$LB_HTTP_PROXY" \
      --ports=80 --global --quiet
  fi
}

if [ "${TR_DEPLOY_RECONCILE_LB:-1}" = "1" ]; then
  ensure_http_redirect_lb
fi
