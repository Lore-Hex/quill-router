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

pool_disable_gcloud_http_logging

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

SECRET_NAMES=""
if ! SECRET_NAMES="$(gc secrets list --format='value(name)' 2>/dev/null)"; then
  echo "ERROR: could not list Secret Manager inventory in project ${PROJECT_ID}. Nothing was changed." >&2
  exit 1
fi

deploy_pool_job() {
  local job_name="$1"
  local args="$2"
  local timeout="$3"
  local set_env_vars="$4"
  local set_secrets="$5"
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
      --set-secrets="$set_secrets" \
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
      printf '%s\n' "$redacted" | redact_addresses >&2 || true
    fi
    exit 1
  fi
}

# Both jobs get TR_AUCTION_ENABLED=true in dark and in live, because the schema
# job refuses to run when it is off, and the round job is the tool that runs
# rounds by hand, or by the schedule, while the worker is idle.
pool_build_common_env_vars "true"

# Schema job: never scheduled and never executed by releases; the operator runs
# it manually when preparing or migrating the exchange database.
schema_set_env_vars="$(pool_join_env_vars "${POOL_COMMON_ENV_VARS[@]}")"
schema_set_secrets="$POOL_BASE_SET_SECRETS"
deploy_pool_job \
  "$POOL_SCHEMA_JOB_NAME" \
  "-m,trusted_router.token_auction.schema_cli" \
  "5m" \
  "$schema_set_env_vars" \
  "$schema_set_secrets"

# Round job: overlapping executions are harmless and intentionally not
# prevented. Cloud Run has no single-concurrency setting for jobs; an
# execution can wait for the next minute, and a slow one can run into the
# next, so two can be alive at once. The book refuses a second round for a
# grade (it locks the grade row without waiting, and allows one round per
# grade per minute), the lapse sweep skips grants locked by another
# transaction, and the ledger worker needs no lock: the credit ledger answers
# each event id once, so a second worker's calls are replays that move nothing.
pool_build_round_secrets "$SECRET_NAMES"
if [ -n "$POOL_MISSING_EMAIL_SECRETS_LIST" ]; then
  log "Pool round job: e-mail secret(s) absent (${POOL_MISSING_EMAIL_SECRETS_LIST}); the round job will not be able to send e-mail."
fi
pool_build_round_env "true"
deploy_pool_job \
  "$POOL_ROUND_JOB_NAME" \
  "-m,trusted_router.token_auction.tick_cli,--budget-seconds,40" \
  "150s" \
  "$POOL_ROUND_SET_ENV_VARS" \
  "$POOL_ROUND_SET_SECRETS"

redact_addresses --stderr gc run jobs add-iam-policy-binding "$POOL_ROUND_JOB_NAME" \
  --region="$TR_POOL_REGION" \
  --member="serviceAccount:${RUN_SERVICE_ACCOUNT}" \
  --role=roles/run.invoker \
  --quiet >/dev/null

POOL_PLACEHOLDER_SCHEDULE="0 0 1 1 *"
POOL_REAL_SCHEDULE="* * * * *"

describe_scheduler_cmd="gcloud --project ${PROJECT_ID} scheduler jobs describe ${POOL_ROUND_SCHEDULER_NAME} --location=${TR_POOL_REGION} --format='value(state,schedule)'"
pause_scheduler_cmd="gcloud --project ${PROJECT_ID} scheduler jobs pause ${POOL_ROUND_SCHEDULER_NAME} --location=${TR_POOL_REGION}"
delete_scheduler_cmd="gcloud --project ${PROJECT_ID} scheduler jobs delete ${POOL_ROUND_SCHEDULER_NAME} --location=${TR_POOL_REGION}"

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
  local nl=$'\n'
  if [[ "$raw" == *"$nl"* ]] || [[ "$raw" != *"$tab"* ]]; then
    SCHEDULER_STATE=""
    SCHEDULER_SCHEDULE=""
    return 1
  fi
  SCHEDULER_STATE="${raw%%"$tab"*}"
  SCHEDULER_SCHEDULE="${raw#*"$tab"}"
  if [ -z "$SCHEDULER_STATE" ] || [ -z "$SCHEDULER_SCHEDULE" ]; then
    SCHEDULER_STATE=""
    SCHEDULER_SCHEDULE=""
    return 1
  fi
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

read_scheduler_after_repair() {
  local attempt output
  local seen_state=""
  local seen_schedule=""
  for attempt in 1 2 3; do
    if output="$(gc scheduler jobs describe "$POOL_ROUND_SCHEDULER_NAME" \
        --location="$TR_POOL_REGION" \
        --format='value(state,schedule)' 2>/dev/null)" \
        && parse_scheduler_describe "$output"; then
      seen_state="$SCHEDULER_STATE"
      seen_schedule="$SCHEDULER_SCHEDULE"
      if [ "$SCHEDULER_SCHEDULE" = "$POOL_PLACEHOLDER_SCHEDULE" ] \
          && { [ "$SCHEDULER_STATE" = "ENABLED" ] || [ "$SCHEDULER_STATE" = "PAUSED" ]; }; then
        return 0
      fi
    fi
    if [ "$attempt" -eq 1 ]; then
      sleep 2
    elif [ "$attempt" -eq 2 ]; then
      sleep 4
    fi
  done
  SCHEDULER_STATE="$seen_state"
  SCHEDULER_SCHEDULE="$seen_schedule"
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

  echo "CRITICAL: ${what_failed} for Cloud Scheduler job ${POOL_ROUND_SCHEDULER_NAME} in ${TR_POOL_REGION}; the schedule may be RUNNING without the operator having started it. Check it with: ${describe_scheduler_cmd} and pause it with: ${pause_scheduler_cmd}; if pause is refused, delete it with: ${delete_scheduler_cmd} and the next release creates it again, paused." >&2
  exit 1
}

finish_scheduler_creation() {
  local needs_pause="$1"

  if [ "$needs_pause" = "1" ]; then
    if ! gc scheduler jobs pause "$POOL_ROUND_SCHEDULER_NAME" \
        --location="$TR_POOL_REGION" \
        --quiet >/dev/null; then
      echo "ERROR: failed to pause Cloud Scheduler job ${POOL_ROUND_SCHEDULER_NAME} in ${TR_POOL_REGION}: it is, or may be, ENABLED at the placeholder cadence (${POOL_PLACEHOLDER_SCHEDULE}), which fires once a year; the next release will finish the creation. Read it with: ${describe_scheduler_cmd}; if it is ENABLED, pause it with: ${pause_scheduler_cmd}" >&2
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

  echo "CRITICAL: Cloud Scheduler job ${POOL_ROUND_SCHEDULER_NAME} may be RUNNING without the operator having started it. Pause it immediately with: ${pause_scheduler_cmd}; if pause is refused, delete it with: ${delete_scheduler_cmd} and the next release creates it again, paused." >&2
  exit 1
}

fail_after_placeholder_repair() {
  local message="$1"

  gc scheduler jobs pause "$POOL_ROUND_SCHEDULER_NAME" \
    --location="$TR_POOL_REGION" \
    --quiet >/dev/null 2>&1 || true

  # One line: what failed, that the schedule may be ENABLED, and that the pause
  # was tried and not read back.
  echo "ERROR: ${message} The schedule may be ENABLED, at the placeholder cadence (${POOL_PLACEHOLDER_SCHEDULE}) unless this line names another. A pause was attempted and not confirmed: check the state with: ${describe_scheduler_cmd}; if it is ENABLED, pause it with: ${pause_scheduler_cmd}" >&2
  exit 1
}

# `scheduler jobs create http` can take effect and still report a failure (for
# example a timeout after Cloud Scheduler accepted the request), leaving the
# schedule ENABLED at the placeholder cadence. Attempt a blind pause (ignoring
# refusal if no schedule exists) and confirm PAUSED via read-back before
# exiting so the release never leaves an ENABLED schedule without saying so.
fail_after_unconfirmed_scheduler_create() {
  gc scheduler jobs pause "$POOL_ROUND_SCHEDULER_NAME" \
    --location="$TR_POOL_REGION" \
    --quiet >/dev/null 2>&1 || true

  if wait_scheduler_paused; then
    echo "ERROR: the creation of Cloud Scheduler job ${POOL_ROUND_SCHEDULER_NAME} in ${TR_POOL_REGION} was not confirmed: gcloud reported a failure, but the schedule exists. It may have been ENABLED at the placeholder cadence (${POOL_PLACEHOLDER_SCHEDULE}); a pause was attempted and confirmed, and it now reads PAUSED. The next release finishes the creation. Read it with: ${describe_scheduler_cmd}" >&2
    exit 1
  fi

  echo "ERROR: the creation of Cloud Scheduler job ${POOL_ROUND_SCHEDULER_NAME} in ${TR_POOL_REGION} was not confirmed: gcloud reported a failure. The schedule may exist ENABLED at the placeholder cadence (${POOL_PLACEHOLDER_SCHEDULE}), which fires once a year; a pause was attempted and NOT confirmed. Read it with: ${describe_scheduler_cmd}; if it is ENABLED, pause it with: ${pause_scheduler_cmd}; if no schedule exists, the next release creates it." >&2
  exit 1
}

# A schedule at the placeholder cadence in a state other than ENABLED or PAUSED
# (for example UPDATE_FAILED or DISABLED) cannot be paused directly: Cloud
# Scheduler refuses `pause` with FAILED_PRECONDITION for any state except
# ENABLED. Retry the update at the placeholder cadence (never the every-minute
# cadence while the state is not known to be PAUSED) so UPDATE_FAILED can
# recover to ENABLED; if that does not leave it confirmed ENABLED or PAUSED at
# the placeholder cadence, attempt one pause (ignoring refusal) before failing
# with the delete recovery command so a repair that enabled the schedule does
# not leave it ENABLED without a pause attempt.
repair_placeholder_schedule() {
  local initial_state="$1"

  log "Pool round schedule ${POOL_ROUND_SCHEDULER_NAME} is ${initial_state} at placeholder cadence; retrying update at placeholder cadence"
  if ! gc scheduler jobs update http "$POOL_ROUND_SCHEDULER_NAME" \
      --schedule="$POOL_PLACEHOLDER_SCHEDULE" \
      "${scheduler_common[@]}" >/dev/null 2>&1; then
    fail_after_placeholder_repair "Cloud Scheduler job ${POOL_ROUND_SCHEDULER_NAME} in ${TR_POOL_REGION} was ${initial_state} at placeholder cadence and the repair update failed. Delete it with: ${delete_scheduler_cmd}; after which the next release creates it again, paused."
  fi

  if ! read_scheduler_after_repair; then
    if [ -z "$SCHEDULER_STATE" ]; then
      fail_after_placeholder_repair "could not read back Cloud Scheduler job ${POOL_ROUND_SCHEDULER_NAME} in ${TR_POOL_REGION} after attempting to repair state ${initial_state} at placeholder cadence. Delete it with: ${delete_scheduler_cmd}; after which the next release creates it again, paused."
    elif [ "$SCHEDULER_SCHEDULE" != "$POOL_PLACEHOLDER_SCHEDULE" ]; then
      fail_after_placeholder_repair "Cloud Scheduler job ${POOL_ROUND_SCHEDULER_NAME} in ${TR_POOL_REGION} is ${SCHEDULER_STATE} with cadence '${SCHEDULER_SCHEDULE}' instead of placeholder (${POOL_PLACEHOLDER_SCHEDULE}) after repair. Delete it with: ${delete_scheduler_cmd}; after which the next release creates it again, paused."
    else
      fail_after_placeholder_repair "Cloud Scheduler job ${POOL_ROUND_SCHEDULER_NAME} in ${TR_POOL_REGION} is still ${SCHEDULER_STATE} after repairing at placeholder cadence. Delete it with: ${delete_scheduler_cmd}; after which the next release creates it again, paused."
    fi
  fi

  case "$SCHEDULER_STATE" in
    PAUSED)
      finish_scheduler_creation 0
      ;;
    ENABLED)
      finish_scheduler_creation 1
      ;;
    *)
      fail_after_placeholder_repair "Cloud Scheduler job ${POOL_ROUND_SCHEDULER_NAME} in ${TR_POOL_REGION} is still ${SCHEDULER_STATE} after repairing at placeholder cadence. Delete it with: ${delete_scheduler_cmd}; after which the next release creates it again, paused."
      ;;
  esac
}

# Cloud Scheduler cannot create a job directly in PAUSED state, and releases
# must never start or alter an existing schedule. New schedules are created with
# a placeholder cadence, paused, confirmed PAUSED, and only then updated to
# every minute; once at the real cadence, releases leave the schedule untouched.
scheduler_describe=""
scheduler_describe_err=""
scheduler_describe_ok=0
scheduler_describe_err_file="$(mktemp "${TMPDIR:-/tmp}/pool-scheduler-describe.XXXXXX")"
trap '[ -z "${scheduler_describe_err_file-}" ] || rm -f "$scheduler_describe_err_file"' EXIT
if scheduler_describe="$(gc scheduler jobs describe "$POOL_ROUND_SCHEDULER_NAME" \
    --location="$TR_POOL_REGION" \
    --format='value(state,schedule)' 2>"$scheduler_describe_err_file")"; then
  scheduler_describe_ok=1
else
  scheduler_describe_err="$(cat "$scheduler_describe_err_file" 2>/dev/null || true)"
fi
rm -f "$scheduler_describe_err_file"
scheduler_describe_err_file=""
trap - EXIT

if [ "$scheduler_describe_ok" -eq 1 ]; then
  if ! parse_scheduler_describe "$scheduler_describe"; then
    echo "ERROR: could not parse state and cadence for Cloud Scheduler job ${POOL_ROUND_SCHEDULER_NAME} in ${TR_POOL_REGION}; the release cannot tell the schedule's state. Inspect it with: ${describe_scheduler_cmd}" >&2
    exit 1
  fi

  if [ "$SCHEDULER_SCHEDULE" = "$POOL_PLACEHOLDER_SCHEDULE" ]; then
    case "$SCHEDULER_STATE" in
      PAUSED)
        finish_scheduler_creation 0
        ;;
      ENABLED)
        finish_scheduler_creation 1
        ;;
      *)
        repair_placeholder_schedule "$SCHEDULER_STATE"
        ;;
    esac
  elif [ "$SCHEDULER_SCHEDULE" = "$POOL_REAL_SCHEDULE" ]; then
    case "$SCHEDULER_STATE" in
      ENABLED|PAUSED)
        log "Pool round schedule ${POOL_ROUND_SCHEDULER_NAME} is ${SCHEDULER_STATE}; left as it is"
        ;;
      *)
        echo "WARNING: Cloud Scheduler job ${POOL_ROUND_SCHEDULER_NAME} in ${TR_POOL_REGION} is ${SCHEDULER_STATE}; the release left it as it is. Deleting it with: ${delete_scheduler_cmd} and releasing again recreates it paused." >&2
        ;;
    esac
  else
    echo "WARNING: Cloud Scheduler job ${POOL_ROUND_SCHEDULER_NAME} has cadence '${SCHEDULER_SCHEDULE}', not every minute; the release left it as it is. Deleting it and releasing again recreates it paused." >&2
  fi
else
  case "$scheduler_describe_err" in
    *NOT_FOUND*)
      ;;
    *)
      echo "ERROR: could not read Cloud Scheduler job ${POOL_ROUND_SCHEDULER_NAME} in ${TR_POOL_REGION}: the read failed for a reason other than \"not found\". Nothing about the schedule was changed. Read it with: ${describe_scheduler_cmd}" >&2
      exit 1
      ;;
  esac
  if ! gc scheduler jobs create http "$POOL_ROUND_SCHEDULER_NAME" \
      --schedule="$POOL_PLACEHOLDER_SCHEDULE" \
      "${scheduler_common[@]}" >/dev/null; then
    fail_after_unconfirmed_scheduler_create
  fi
  finish_scheduler_creation 1
fi
