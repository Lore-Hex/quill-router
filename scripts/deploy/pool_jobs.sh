#!/usr/bin/env bash
# Deploy the Pool (token auction) Cloud Run jobs and the minute round schedule.
#
# Opt-in via TR_POOL_DEPLOY (0/unset=off, dark, 1=live). When off or invalid,
# this script exits before sourcing _lib.sh so a default control-plane release
# makes no cloud call at all, not even `gcloud projects describe`.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=scripts/deploy/pool_settings.sh
source "${SCRIPT_DIR}/pool_settings.sh"

if ! POOL_DEPLOY_MODE="$(pool_deploy_mode)"; then
  exit 1
fi
if [ "$POOL_DEPLOY_MODE" = "off" ]; then
  echo "Pool jobs deploy is opt-in (TR_POOL_DEPLOY=dark or 1); skipping." >&2
  exit 0
fi

# Source the shared deploy library only once opt-in is confirmed; _lib.sh
# resolves PROJECT_NUMBER via gcloud when sourced.
# shellcheck source=scripts/deploy/_lib.sh
source "${SCRIPT_DIR}/_lib.sh"

if ! gc artifacts docker images describe "$IMAGE" >/dev/null 2>&1; then
  log "refusing Pool jobs deploy: image ${IMAGE} does not exist"
  exit 1
fi

if ! pool_resolve_database; then
  exit 1
fi

join_env_vars() {
  local IFS='|'
  printf '^|^%s' "$*"
}

deploy_pool_job() {
  local job_name="$1"
  local args="$2"
  local timeout="$3"
  local set_env_vars="$4"
  local mutation

  if gc run jobs describe "$job_name" --region "$TR_POOL_REGION" >/dev/null 2>&1; then
    mutation=update
  else
    mutation=create
  fi

  local output=""
  if ! output="$(
    gc run jobs "$mutation" "$job_name" \
      --region "$TR_POOL_REGION" \
      --image "$IMAGE" \
      --command="/app/.venv/bin/python" \
      --args="$args" \
      --service-account "$CONTROL_RUN_SERVICE_ACCOUNT" \
      --network "${TR_CLOUD_RUN_NETWORK:-default}" \
      --subnet "${TR_CLOUD_RUN_SUBNET:-default}" \
      --vpc-egress private-ranges-only \
      --set-env-vars "$set_env_vars" \
      --set-secrets="TR_SENTRY_DSN=trustedrouter-sentry-dsn:latest" \
      --max-retries=0 \
      --task-timeout="$timeout" \
      --cpu=1 \
      --memory=512Mi \
      --quiet 2>&1
  )"; then
    # gcloud's own error text can repeat an argument: nothing of the
    # database's settings may reach the log that way.
    local redacted
    redacted="$(pool_redact_text "$output" "$set_env_vars")"
    log "ERROR: failed to ${mutation} Cloud Run job ${job_name} in ${TR_POOL_REGION}"
    if [ -n "$redacted" ]; then
      printf '%s\n' "$redacted" >&2
    fi
    exit 1
  fi
}

# Both jobs receive TR_AUCTION_ENABLED=true in both dark and live modes: the
# schema job refuses to run when disabled, and whether minute rounds execute is
# governed solely by whether the operator has resumed the schedule below.
common_env_vars=(
  "TR_ENVIRONMENT=worker"
  "TR_SERVICE_SURFACE=control"
  "TR_STORAGE_BACKEND=spanner-clickhouse"
  "TR_GCP_PROJECT_ID=${PROJECT_ID}"
  "TR_SPANNER_INSTANCE_ID=${SPANNER_INSTANCE_ID}"
  "TR_SPANNER_DATABASE_ID=${SPANNER_DATABASE_ID}"
  "TR_SPANNER_POOL_SIZE=2"
  "TR_AUCTION_ENABLED=true"
  "TR_AUCTION_DATABASE_URL=${POOL_DATABASE_URL}"
  "TR_AUCTION_DATABASE_AUTH=gcp-iam"
  "TR_AUCTION_DATABASE_CA_PEM=${POOL_DATABASE_CA_PEM}"
)

# Schema job: never scheduled and never executed by releases; the operator runs
# it manually when preparing or migrating the exchange database.
schema_set_env_vars="$(join_env_vars "${common_env_vars[@]}")"
deploy_pool_job \
  "$POOL_SCHEMA_JOB_NAME" \
  "-m,trusted_router.token_auction.schema_cli" \
  "5m" \
  "$schema_set_env_vars"

# Round job: overlapping executions are harmless and intentionally not
# prevented. Cloud Run has no single-concurrency setting for jobs; an
# execution can wait for the next minute, and a slow one can run into the
# next, so two can be alive at once. The book refuses a second round for a
# grade (it locks the grade row without waiting, and allows one round per
# grade per minute), the lapse sweep skips grants locked by another
# transaction, and the ledger worker needs no lock: the credit ledger answers
# each event id once, so a second worker's calls are replays that move nothing.
#
# Only the round job enables the operational analytics outbox: its heartbeat
# (job:auction-tick) is recorded through the Store's operational outbox and
# would be dropped without it.
round_env_vars=(
  "${common_env_vars[@]}"
  "TR_OPERATIONAL_ANALYTICS_OUTBOX_ENABLED=true"
)
round_set_env_vars="$(join_env_vars "${round_env_vars[@]}")"
deploy_pool_job \
  "$POOL_ROUND_JOB_NAME" \
  "-m,trusted_router.token_auction.tick_cli,--budget-seconds,40" \
  "150s" \
  "$round_set_env_vars"

gc run jobs add-iam-policy-binding "$POOL_ROUND_JOB_NAME" \
  --region="$TR_POOL_REGION" \
  --member="serviceAccount:${RUN_SERVICE_ACCOUNT}" \
  --role=roles/run.invoker \
  --quiet >/dev/null

POOL_PLACEHOLDER_SCHEDULE="0 0 1 1 *"
POOL_REAL_SCHEDULE="* * * * *"

scheduler_uri="https://${TR_POOL_REGION}-run.googleapis.com/apis/run.googleapis.com/v1/namespaces/${PROJECT_ID}/jobs/${POOL_ROUND_JOB_NAME}:run"
scheduler_common=(
  --location="$TR_POOL_REGION"
  --time-zone=UTC
  --uri="$scheduler_uri"
  --http-method=POST
  --oauth-service-account-email="$RUN_SERVICE_ACCOUNT"
  --attempt-deadline=30s
  --max-retry-attempts=0
  --quiet
)

SCHEDULER_STATE=""
SCHEDULER_SCHEDULE=""

parse_scheduler_describe() {
  local raw="$1"
  local tab=$'\t'
  if [[ "$raw" != *"$tab"* ]]; then
    SCHEDULER_STATE=""
    SCHEDULER_SCHEDULE=""
    return 1
  fi
  SCHEDULER_STATE="${raw%%"$tab"*}"
  SCHEDULER_SCHEDULE="${raw#*"$tab"}"
  return 0
}

wait_scheduler_paused() {
  local attempt output
  for attempt in 1 2 3; do
    if output="$(gc scheduler jobs describe "$POOL_ROUND_SCHEDULER_NAME" \
        --location="$TR_POOL_REGION" \
        --format='value(state,schedule)' 2>/dev/null)" \
        && parse_scheduler_describe "$output" \
        && [ "$SCHEDULER_STATE" = "PAUSED" ]; then
      return 0
    fi
    if [ "$attempt" -eq 1 ]; then
      sleep 2
    elif [ "$attempt" -eq 2 ]; then
      sleep 4
    fi
  done
  return 1
}

read_scheduler_after_update() {
  local attempt output
  for attempt in 1 2 3; do
    if output="$(gc scheduler jobs describe "$POOL_ROUND_SCHEDULER_NAME" \
        --location="$TR_POOL_REGION" \
        --format='value(state,schedule)' 2>/dev/null)" \
        && parse_scheduler_describe "$output" \
        && [ "$SCHEDULER_SCHEDULE" = "$POOL_REAL_SCHEDULE" ]; then
      return 0
    fi
    if [ "$attempt" -eq 1 ]; then
      sleep 2
    elif [ "$attempt" -eq 2 ]; then
      sleep 4
    fi
  done
  return 1
}

# After `scheduler jobs update http` is attempted, the cadence change may have
# landed and resumed the schedule even if the update call failed or the
# read-back could not confirm it. Because a later release leaves any schedule
# already at the every-minute cadence alone, exiting without pausing first
# could leave rounds running without the operator having started them. Try to
# pause without knowing the state (Cloud Scheduler refuses to pause a job that
# is not ENABLED, so a refusal is expected when all is well), then verify
# PAUSED before deciding between ERROR and CRITICAL.
fail_after_unconfirmed_scheduler_update() {
  local what_failed="$1"

  gc scheduler jobs pause "$POOL_ROUND_SCHEDULER_NAME" \
    --location="$TR_POOL_REGION" \
    --quiet >/dev/null 2>&1 || true

  if wait_scheduler_paused; then
    echo "ERROR: ${what_failed} for Cloud Scheduler job ${POOL_ROUND_SCHEDULER_NAME} in ${TR_POOL_REGION}; the schedule is PAUSED. A later release finishes the creation if the cadence is still the placeholder (${POOL_PLACEHOLDER_SCHEDULE}) and leaves the schedule alone if it is already every minute (${POOL_REAL_SCHEDULE})." >&2
    exit 1
  fi

  echo "CRITICAL: ${what_failed} for Cloud Scheduler job ${POOL_ROUND_SCHEDULER_NAME} in ${TR_POOL_REGION}; the schedule may be RUNNING without the operator having started it. Check it with: gcloud --project ${PROJECT_ID} scheduler jobs describe ${POOL_ROUND_SCHEDULER_NAME} --location=${TR_POOL_REGION} --format='value(state,schedule)' and pause it with: gcloud --project ${PROJECT_ID} scheduler jobs pause ${POOL_ROUND_SCHEDULER_NAME} --location=${TR_POOL_REGION}" >&2
  exit 1
}

finish_scheduler_creation() {
  local needs_pause="$1"

  if [ "$needs_pause" = "1" ]; then
    if ! gc scheduler jobs pause "$POOL_ROUND_SCHEDULER_NAME" \
        --location="$TR_POOL_REGION" \
        --quiet >/dev/null; then
      echo "ERROR: failed to pause Cloud Scheduler job ${POOL_ROUND_SCHEDULER_NAME} in ${TR_POOL_REGION}; the next release will finish the creation." >&2
      exit 1
    fi
  fi

  if ! wait_scheduler_paused; then
    echo "ERROR: failed to read back PAUSED state for Cloud Scheduler job ${POOL_ROUND_SCHEDULER_NAME} in ${TR_POOL_REGION}; the next release will finish the creation." >&2
    exit 1
  fi

  if ! gc scheduler jobs update http "$POOL_ROUND_SCHEDULER_NAME" \
      --schedule="$POOL_REAL_SCHEDULE" \
      "${scheduler_common[@]}" >/dev/null; then
    fail_after_unconfirmed_scheduler_update "failed to update cadence"
  fi

  if ! read_scheduler_after_update; then
    fail_after_unconfirmed_scheduler_update "failed to confirm cadence after updating"
  fi

  if [ "$SCHEDULER_STATE" = "PAUSED" ]; then
    log "Pool round schedule ${POOL_ROUND_SCHEDULER_NAME} is ready and PAUSED"
    return 0
  fi

  if gc scheduler jobs pause "$POOL_ROUND_SCHEDULER_NAME" \
      --location="$TR_POOL_REGION" \
      --quiet >/dev/null 2>&1 \
      && wait_scheduler_paused; then
    echo "WARNING: updating Cloud Scheduler job ${POOL_ROUND_SCHEDULER_NAME} resumed a paused schedule; the script paused it again." >&2
    return 0
  fi

  echo "CRITICAL: Cloud Scheduler job ${POOL_ROUND_SCHEDULER_NAME} may be RUNNING without the operator having started it. Pause it immediately with: gcloud --project ${PROJECT_ID} scheduler jobs pause ${POOL_ROUND_SCHEDULER_NAME} --location=${TR_POOL_REGION}" >&2
  exit 1
}

# Cloud Scheduler cannot create a job directly in PAUSED state, and releases
# must never start or alter an existing schedule. New schedules are created with
# a placeholder cadence, paused, confirmed PAUSED, and only then updated to
# every minute; once at the real cadence, releases leave the schedule untouched.
scheduler_describe=""
if scheduler_describe="$(gc scheduler jobs describe "$POOL_ROUND_SCHEDULER_NAME" \
    --location="$TR_POOL_REGION" \
    --format='value(state,schedule)' 2>/dev/null)"; then
  if ! parse_scheduler_describe "$scheduler_describe"; then
    echo "ERROR: could not parse state and cadence for Cloud Scheduler job ${POOL_ROUND_SCHEDULER_NAME} in ${TR_POOL_REGION}; the next release will finish the creation." >&2
    exit 1
  fi

  if [ "$SCHEDULER_SCHEDULE" = "$POOL_PLACEHOLDER_SCHEDULE" ]; then
    if [ "$SCHEDULER_STATE" = "PAUSED" ]; then
      finish_scheduler_creation 0
    else
      finish_scheduler_creation 1
    fi
  elif [ "$SCHEDULER_SCHEDULE" = "$POOL_REAL_SCHEDULE" ]; then
    log "Pool round schedule ${POOL_ROUND_SCHEDULER_NAME} is ${SCHEDULER_STATE}; left as it is"
  else
    echo "WARNING: Cloud Scheduler job ${POOL_ROUND_SCHEDULER_NAME} has cadence '${SCHEDULER_SCHEDULE}', not every minute; the release left it as it is. Deleting it and releasing again recreates it paused." >&2
  fi
else
  if ! gc scheduler jobs create http "$POOL_ROUND_SCHEDULER_NAME" \
      --schedule="$POOL_PLACEHOLDER_SCHEDULE" \
      "${scheduler_common[@]}" >/dev/null; then
    echo "ERROR: failed to create Cloud Scheduler job ${POOL_ROUND_SCHEDULER_NAME} in ${TR_POOL_REGION}; the next release will finish the creation." >&2
    exit 1
  fi
  finish_scheduler_creation 1
fi
