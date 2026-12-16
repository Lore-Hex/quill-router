#!/usr/bin/env bash
# Deploy the always-on Pool (token auction) rounds worker Cloud Run service.
#
# Opt-in via TR_POOL_DEPLOY (0/unset=off, dark, 1=live). When off, invalid, or
# when TR_POOL_REGION is held by TR_DEPLOY_HOLD_REGIONS, this script exits
# before sourcing _lib.sh so no cloud call is made at all.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=scripts/deploy/pool_settings.sh
source "${SCRIPT_DIR}/pool_settings.sh"
# shellcheck source=scripts/deploy/_deploy_hold.sh
source "${SCRIPT_DIR}/_deploy_hold.sh"

if ! POOL_DEPLOY_MODE="$(pool_deploy_mode)"; then
  exit 1
fi
if [ "$POOL_DEPLOY_MODE" = "off" ]; then
  echo "Pool rounds worker deploy is opt-in (TR_POOL_DEPLOY=dark or 1); skipping." >&2
  exit 0
fi

if deploy_region_is_held "$TR_POOL_REGION"; then
  echo "held: Pool rounds worker not deployed" >&2
  exit 0
fi

pool_disable_gcloud_http_logging

# Source the shared deploy library only once opt-in and region availability are
# confirmed, because _lib.sh resolves PROJECT_NUMBER through gcloud.
# shellcheck source=scripts/deploy/_lib.sh
source "${SCRIPT_DIR}/_lib.sh"

if ! gc artifacts docker images describe "$IMAGE" >/dev/null 2>&1; then
  log "refusing Pool rounds worker deploy: image ${IMAGE} does not exist"
  exit 1
fi

if ! pool_resolve_database; then
  exit 1
fi

SECRET_NAMES=""
if ! SECRET_NAMES="$(gc secrets list --format='value(name)' 2>/dev/null)"; then
  echo "ERROR: could not list Secret Manager inventory in project ${PROJECT_ID}. Nothing was changed." >&2
  exit 1
fi

if [ "$POOL_DEPLOY_MODE" = "live" ]; then
  worker_auction_enabled="true"
else
  worker_auction_enabled="false"
fi

pool_build_round_secrets "$SECRET_NAMES"
if [ -n "$POOL_MISSING_EMAIL_SECRETS_LIST" ]; then
  log "Pool rounds worker: e-mail secret(s) absent (${POOL_MISSING_EMAIL_SECRETS_LIST}); the rounds worker will not be able to send e-mail."
fi
pool_build_round_env "$worker_auction_enabled"

# Keep one always-on instance with CPU allocated so each minute round starts on
# time without waiting for a cold start. Overlapping work during a replacement
# is harmless because the database allows one round per grade per minute and
# the credit ledger answers each event id once. A revision that cannot complete
# a run does not replace one that can: the process answers /health with 503
# until its first run has gone through (or, in dark, until it has read its
# settings), so gcloud run deploy fails after the startup probe's four minutes.
# A later read-back failure still exits non-zero even after the new revision
# has taken over.
deploy_output=""
if ! deploy_output="$(
  gc run deploy "$POOL_ROUNDS_SERVICE_NAME" \
    --region "$TR_POOL_REGION" \
    --image "$IMAGE" \
    --command=/app/.venv/bin/python \
    --args=-m,trusted_router.token_auction.round_worker \
    --service-account "$CONTROL_RUN_SERVICE_ACCOUNT" \
    --port 8080 \
    --cpu 1 \
    --memory 1Gi \
    --min 1 \
    --max 1 \
    --min-instances 1 \
    --max-instances 1 \
    --no-cpu-throttling \
    --concurrency 1 \
    --timeout 10 \
    --ingress internal \
    --no-allow-unauthenticated \
    --network "${TR_CLOUD_RUN_NETWORK:-default}" \
    --subnet "${TR_CLOUD_RUN_SUBNET:-default}" \
    --vpc-egress private-ranges-only \
    --set-env-vars "$POOL_ROUND_SET_ENV_VARS" \
    --set-secrets="$POOL_ROUND_SET_SECRETS" \
    --startup-probe 'httpGet.path=/health,httpGet.port=8080,periodSeconds=5,timeoutSeconds=2,failureThreshold=48' \
    --liveness-probe 'httpGet.path=/health,httpGet.port=8080,periodSeconds=10,timeoutSeconds=5,failureThreshold=6' \
    --quiet 2>&1
)"; then
  # gcloud's own error text can repeat an argument, so redact Pool's database
  # settings before printing anything to standard error.
  redacted="$(pool_redact_text "$deploy_output" "$POOL_ROUND_SET_ENV_VARS")"
  echo "ERROR: failed to deploy Cloud Run service ${POOL_ROUNDS_SERVICE_NAME} in ${TR_POOL_REGION}" >&2
  if [ -n "$redacted" ]; then
    printf '%s\n' "$redacted" | redact_addresses >&2 || true
  fi
  exit 1
fi

service_json=""
service_describe_status=0
service_json="$(gc run services describe "$POOL_ROUNDS_SERVICE_NAME" \
    --region "$TR_POOL_REGION" \
    --format=json 2>/dev/null)" || service_describe_status=$?
if [ "$service_describe_status" -ne 0 ]; then
  echo "ERROR: Cloud Run service ${POOL_ROUNDS_SERVICE_NAME} in ${TR_POOL_REGION} failed read-back check: the service document could not be read (exit ${service_describe_status})." >&2
  exit 1
fi
if [ -z "$service_json" ]; then
  echo "ERROR: Cloud Run service ${POOL_ROUNDS_SERVICE_NAME} in ${TR_POOL_REGION} failed read-back check: the service document could not be read." >&2
  exit 1
fi

iam_policy_json=""
if ! iam_policy_json="$(gc run services get-iam-policy "$POOL_ROUNDS_SERVICE_NAME" \
    --region "$TR_POOL_REGION" \
    --format=json 2>/dev/null)" || [ -z "$iam_policy_json" ]; then
  echo "ERROR: Cloud Run service ${POOL_ROUNDS_SERVICE_NAME} in ${TR_POOL_REGION} failed read-back check: the IAM policy document could not be read." >&2
  exit 1
fi

# Verify what Cloud Run reports back without ever printing any part of either
# document, which carries Pool's database settings and IAM bindings.
verify_reason=""
if ! verify_reason="$(
  printf '%s\0%s' "$service_json" "$iam_policy_json" \
    | python3 "${SCRIPT_DIR}/pool_rounds_check.py" \
      "$IMAGE" "$CONTROL_RUN_SERVICE_ACCOUNT" "$worker_auction_enabled" 2>/dev/null
)"; then
  nl=$'\n'
  case "$verify_reason" in
    "pool_rounds_check: "*)
      if [[ "$verify_reason" != *"$nl"* ]]; then
        verify_reason="${verify_reason#pool_rounds_check: }"
      else
        verify_reason="the service document could not be read"
      fi
      ;;
    *)
      verify_reason="the service document could not be read"
      ;;
  esac
  echo "ERROR: Cloud Run service ${POOL_ROUNDS_SERVICE_NAME} in ${TR_POOL_REGION} failed read-back check: ${verify_reason}." >&2
  exit 1
fi

if [ "$POOL_DEPLOY_MODE" = "live" ]; then
  log "Pool rounds worker: deployed in ${TR_POOL_REGION}, running rounds"
else
  log "Pool rounds worker: deployed in ${TR_POOL_REGION}, idle"
fi
