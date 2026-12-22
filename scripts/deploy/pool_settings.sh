# shellcheck shell=bash
# shellcheck disable=SC2034  # read by the scripts that source this library
# Shared opt-in mode, resource names, Cloud SQL lookup, and workspace allow-list
# helpers for Pool (token auction) deployment scripts.
#
# This library intentionally has no `set` statement and performs no top-level
# commands, subshells, or cloud calls when sourced. Control-plane releases
# source it unconditionally, so keeping sourcing side-effect free preserves the
# default off path with zero extra cloud calls.

TR_POOL_SQL_INSTANCE="${TR_POOL_SQL_INSTANCE:-exchange-pg}"
TR_POOL_SQL_DATABASE="${TR_POOL_SQL_DATABASE:-exchange}"
# Pool's jobs, rounds worker, and schedule run in the exchange database's
# region, kept separate from REGION and TR_PRIMARY_REGION so a control-plane
# region change cannot move them away from the private Cloud SQL instance.
TR_POOL_REGION="${TR_POOL_REGION:-us-central1}"

POOL_SCHEMA_JOB_NAME="trusted-router-pool-schema"
POOL_ROUND_JOB_NAME="trusted-router-pool-round"
POOL_ROUND_SCHEDULER_NAME="trusted-router-pool-round-every-minute"
POOL_ROUNDS_SERVICE_NAME="trusted-router-pool-rounds"
POOL_BASE_SET_SECRETS="TR_SENTRY_DSN=trustedrouter-sentry-dsn:latest"

# Resolve TR_POOL_DEPLOY into exactly one of: off, dark, live.
# Exact match only: unknown values fail closed without trimming or case folding.
pool_deploy_mode() {
  local raw="${TR_POOL_DEPLOY-}"
  case "$raw" in
    ""|0)
      printf 'off\n'
      return 0
      ;;
    dark)
      printf 'dark\n'
      return 0
      ;;
    1)
      printf 'live\n'
      return 0
      ;;
    *)
      echo "ERROR: invalid TR_POOL_DEPLOY value; expected 0 (or unset), dark, or 1. Nothing was changed." >&2
      return 1
      ;;
  esac
}

# Switch gcloud HTTP logging off for the calling script's own gcloud calls.
# Setting the environment variable overrides gcloud's core/log_http property so
# reads and deploys cannot write Pool's connection string, address, server CA,
# or workspace ids to standard error.
#
# Limit: this covers only the calling script's own gcloud calls (and child
# processes it spawns) and the environment setting. It does not cover other
# workflow steps, other workflows, or a release that runs with Pool off while
# the serving revision still carries Pool's settings.
pool_disable_gcloud_http_logging() {
  export CLOUDSDK_CORE_LOG_HTTP=false
}

# The one-line reason the parser gave for a refusal. Anything else it wrote (a
# traceback could quote the instance document) is replaced by a fixed text.
pool_parser_reason() {
  local text="${1-}"
  local nl=$'\n'
  case "$text" in
    "pool_database: "*)
      if [[ "$text" != *"$nl"* ]]; then
        printf '%s' "${text#pool_database: }"
        return 0
      fi
      ;;
  esac
  printf '%s' "the instance document could not be read"
}

# Resolve Pool's private Cloud SQL connection string and server CA PEM via a
# single read-only describe call. Callers must have already sourced _lib.sh so
# gc, log, PROJECT_ID, and CONTROL_RUN_SERVICE_ACCOUNT are defined.
#
# Sets non-exported caller variables POOL_DATABASE_URL, POOL_DATABASE_CA_PEM,
# and POOL_DATABASE_HOST on success. Never echoes the document or parsed values.
pool_resolve_database() {
  POOL_DATABASE_URL=""
  POOL_DATABASE_CA_PEM=""
  POOL_DATABASE_HOST=""

  local suffix=".gserviceaccount.com"
  local account="${CONTROL_RUN_SERVICE_ACCOUNT-}"
  case "$account" in
    *"$suffix")
      ;;
    *)
      echo "ERROR: Pool is switched on (TR_POOL_DEPLOY) but CONTROL_RUN_SERVICE_ACCOUNT for Cloud SQL instance ${TR_POOL_SQL_INSTANCE} in project ${PROJECT_ID} must end with ${suffix}. Nothing was changed." >&2
      return 1
      ;;
  esac
  local login="${account%"$suffix"}"
  if [ -z "$login" ]; then
    echo "ERROR: Pool is switched on (TR_POOL_DEPLOY) but CONTROL_RUN_SERVICE_ACCOUNT for Cloud SQL instance ${TR_POOL_SQL_INSTANCE} in project ${PROJECT_ID} has no login name before ${suffix}. Nothing was changed." >&2
    return 1
  fi

  local document=""
  local attempt
  # Discard gcloud's stderr on every attempt: with HTTP logging enabled, gcloud
  # writes the response body (including the private address and CA PEM) there.
  for attempt in 1 2 3; do
    if document="$(gc sql instances describe "$TR_POOL_SQL_INSTANCE" --format=json 2>/dev/null)" && [ -n "$document" ]; then
      break
    fi
    document=""
    if [ "$attempt" -eq 1 ]; then
      sleep 2
    elif [ "$attempt" -eq 2 ]; then
      sleep 4
    fi
  done
  if [ -z "$document" ]; then
    echo "ERROR: Pool is switched on (TR_POOL_DEPLOY) but the release cannot read the Cloud SQL instance ${TR_POOL_SQL_INSTANCE} in project ${PROJECT_ID}. The identity that runs the release needs permission cloudsql.instances.get on it (roles/cloudsql.viewer). Nothing was changed. To see gcloud's own error, run: gcloud sql instances describe ${TR_POOL_SQL_INSTANCE} --project ${PROJECT_ID}" >&2
    return 1
  fi

  local library_dir
  library_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
  local parser="${library_dir}/pool_database.py"

  # The answer is read from the parser's standard output alone, so nothing it
  # might write beside the answer can end up inside a setting; the reason for
  # a refusal is read in a second run that keeps only its standard error.
  local dsn_out="" ca_out="" reason=""
  if ! dsn_out="$(printf '%s' "$document" | python3 "$parser" dsn --login "$login" --database "$TR_POOL_SQL_DATABASE" 2>/dev/null)" || [ -z "$dsn_out" ]; then
    reason="$(printf '%s' "$document" | python3 "$parser" dsn --login "$login" --database "$TR_POOL_SQL_DATABASE" 2>&1 >/dev/null)" || true
    echo "ERROR: Pool is switched on (TR_POOL_DEPLOY) but for Cloud SQL instance ${TR_POOL_SQL_INSTANCE} in project ${PROJECT_ID}, the instance's private address cannot be used: $(pool_parser_reason "$reason"). Nothing was changed." >&2
    return 1
  fi

  if ! ca_out="$(printf '%s' "$document" | python3 "$parser" ca 2>/dev/null)" || [ -z "$ca_out" ]; then
    reason="$(printf '%s' "$document" | python3 "$parser" ca 2>&1 >/dev/null)" || true
    echo "ERROR: Pool is switched on (TR_POOL_DEPLOY) but for Cloud SQL instance ${TR_POOL_SQL_INSTANCE} in project ${PROJECT_ID}, the instance's server certificate authority cannot be used: $(pool_parser_reason "$reason"). Nothing was changed." >&2
    return 1
  fi

  local host_prefix="${dsn_out#host=}"
  local host="${host_prefix%% *}"
  POOL_DATABASE_URL="$dsn_out"
  POOL_DATABASE_CA_PEM="$ca_out"
  POOL_DATABASE_HOST="$host"
  return 0
}

# Print a text with Pool's values replaced by [redacted], longest first: any
# whole argument the caller passes (such as a --set-env-vars value), the whole
# certificate authority, the connection string, the whole workspace list, every
# non-empty line of the certificate authority on its own, the address inside
# the connection string, and each workspace id on its own. For gcloud output
# that is about to be shown: its error text can repeat a refused argument,
# including with newlines escaped or with one workspace id alone.
#
# This is a filter on text: it removes these values wherever their own
# characters appear, whatever surrounds them. A rendering that changes the
# characters themselves (percent-encoding, base64) is outside its scope, and
# gcloud does not render its arguments that way.
pool_redact_text() {
  local text="${1-}"
  if [ "$#" -gt 0 ]; then
    shift
  fi

  local whole_list="${POOL_ALLOWED_WORKSPACES-}"
  if [ "$whole_list" = "*" ]; then
    whole_list=""
  fi

  local needle
  for needle in "$@" "${POOL_DATABASE_CA_PEM-}" "${POOL_DATABASE_URL-}" "$whole_list"; do
    if [ -n "$needle" ]; then
      text="${text//"$needle"/[redacted]}"
    fi
  done

  if [ -n "${POOL_DATABASE_CA_PEM-}" ]; then
    local cert_line=""
    while IFS= read -r cert_line || [ -n "$cert_line" ]; do
      if [ -n "$cert_line" ]; then
        text="${text//"$cert_line"/[redacted]}"
      fi
    done <<<"${POOL_DATABASE_CA_PEM}"
  fi

  if [ -n "${POOL_DATABASE_HOST-}" ]; then
    text="${text//"${POOL_DATABASE_HOST}"/[redacted]}"
  fi

  if [ -n "$whole_list" ]; then
    # Longest id first. An id that is the start of another one would
    # otherwise be replaced inside it and leave the rest of the longer id.
    local -a workspace_ids=()
    local remaining="${whole_list},"
    local workspace_id=""
    local longest=0
    while [ -n "$remaining" ]; do
      workspace_id="${remaining%%,*}"
      remaining="${remaining#*,}"
      if [ -n "$workspace_id" ]; then
        workspace_ids+=("$workspace_id")
        if [ "${#workspace_id}" -gt "$longest" ]; then
          longest="${#workspace_id}"
        fi
      fi
    done
    local id_length
    for ((id_length = longest; id_length > 0; id_length--)); do
      for workspace_id in ${workspace_ids[@]+"${workspace_ids[@]}"}; do
        if [ "${#workspace_id}" -eq "$id_length" ]; then
          text="${text//"$workspace_id"/[redacted]}"
        fi
      done
    done
  fi

  printf '%s' "$text"
}

# Validate TR_AUCTION_ALLOWED_WORKSPACES for rollout.sh and set non-exported
# caller variables POOL_ALLOWED_WORKSPACES and POOL_ALLOWED_SUMMARY.
#
# An absent list opens Pool to every workspace at runtime, so live mode refuses
# an unset or empty variable; opening Pool to everyone must be written as `*`.
pool_resolve_allow_list() {
  local mode="${1-}"
  POOL_ALLOWED_WORKSPACES=""
  POOL_ALLOWED_SUMMARY=""

  case "$mode" in
    dark|live)
      ;;
    *)
      echo "ERROR: internal error: pool_resolve_allow_list expects dark or live. Nothing was changed." >&2
      return 1
      ;;
  esac

  local raw="${TR_AUCTION_ALLOWED_WORKSPACES-}"
  if [ "$raw" = "*" ]; then
    POOL_ALLOWED_WORKSPACES=""
    POOL_ALLOWED_SUMMARY="every workspace"
    return 0
  fi

  if [ -z "$raw" ]; then
    if [ "$mode" = "live" ]; then
      echo "ERROR: Pool is being switched on for customers (TR_POOL_DEPLOY=1) but TR_AUCTION_ALLOWED_WORKSPACES is not set. Set it to the workspace ids Pool is open to, separated by commas, or to * to open Pool to every workspace. Nothing was changed." >&2
      return 1
    fi
    POOL_ALLOWED_WORKSPACES=""
    POOL_ALLOWED_SUMMARY="no allow-list"
    return 0
  fi

  local nl=$'\n'
  local pattern='^[A-Za-z0-9_-]+(,[A-Za-z0-9_-]+)*$'
  if [[ "$raw" == *"$nl"* ]] || [[ ! "$raw" =~ $pattern ]]; then
    echo "ERROR: invalid TR_AUCTION_ALLOWED_WORKSPACES value; expected comma-separated workspace ids matching [A-Za-z0-9_-]+ with no spaces, or *. Nothing was changed." >&2
    return 1
  fi

  local commas="${raw//[^,]/}"
  local count=$(( ${#commas} + 1 ))
  POOL_ALLOWED_WORKSPACES="$raw"
  if [ "$count" -eq 1 ]; then
    POOL_ALLOWED_SUMMARY="1 listed workspace"
  else
    POOL_ALLOWED_SUMMARY="${count} listed workspaces"
  fi
  return 0
}

# Validate TR_AUCTION_SELLING_PROVIDERS for rollout.sh and set non-exported
# caller variables POOL_SELLING_PROVIDERS and POOL_SELLING_SUMMARY.
#
# An absent list lets no provider sell, so unset is a fine value in every mode.
pool_resolve_selling_list() {
  POOL_SELLING_PROVIDERS=""
  POOL_SELLING_SUMMARY="no provider"

  local raw="${TR_AUCTION_SELLING_PROVIDERS-}"
  if [ -z "$raw" ]; then
    return 0
  fi

  local nl=$'\n'
  local pattern='^[a-z0-9][a-z0-9._-]*(,[a-z0-9][a-z0-9._-]*)*$'
  if [[ "$raw" == *"$nl"* ]] || [[ ! "$raw" =~ $pattern ]]; then
    echo "ERROR: invalid TR_AUCTION_SELLING_PROVIDERS value; expected comma-separated provider slugs matching [a-z0-9][a-z0-9._-]* with no spaces. Nothing was changed." >&2
    return 1
  fi

  local commas="${raw//[^,]/}"
  local count=$(( ${#commas} + 1 ))
  POOL_SELLING_PROVIDERS="$raw"
  if [ "$count" -eq 1 ]; then
    POOL_SELLING_SUMMARY="1 listed provider"
  else
    POOL_SELLING_SUMMARY="${count} listed providers"
  fi
  return 0
}

# Join environment entries with Cloud Run's pipe delimiter so values that
# contain commas or newlines pass without quoting ambiguity.
pool_join_env_vars() {
  local IFS='|'
  printf '^|^%s' "$*"
}

# Join secret bindings with commas for Cloud Run's --set-secrets flag.
pool_join_comma() {
  local IFS=','
  printf '%s' "$*"
}

# Populate POOL_COMMON_ENV_VARS with the environment entries shared by Pool's
# jobs and rounds worker. Callers must have sourced _lib.sh and called
# pool_resolve_database first so PROJECT_ID, SPANNER_INSTANCE_ID,
# SPANNER_DATABASE_ID, POOL_DATABASE_URL, and POOL_DATABASE_CA_PEM are set.
# The single argument sets TR_AUCTION_ENABLED and must be true or false.
pool_build_common_env_vars() {
  local auction_enabled="${1-}"
  case "$auction_enabled" in
    true|false) ;;
    *)
      echo "ERROR: internal error: pool_build_common_env_vars expects true or false. Nothing was changed." >&2
      return 1
      ;;
  esac
  POOL_COMMON_ENV_VARS=(
    "TR_ENVIRONMENT=worker"
    "TR_SERVICE_SURFACE=control"
    "TR_STORAGE_BACKEND=spanner-clickhouse"
    "TR_GCP_PROJECT_ID=${PROJECT_ID}"
    "TR_SPANNER_INSTANCE_ID=${SPANNER_INSTANCE_ID}"
    "TR_SPANNER_DATABASE_ID=${SPANNER_DATABASE_ID}"
    "TR_SPANNER_POOL_SIZE=2"
    "TR_AUCTION_ENABLED=${auction_enabled}"
    "TR_AUCTION_DATABASE_URL=${POOL_DATABASE_URL}"
    "TR_AUCTION_DATABASE_AUTH=gcp-iam"
    "TR_AUCTION_DATABASE_CA_PEM=${POOL_DATABASE_CA_PEM}"
  )
}

# Build the --set-env-vars value for Pool's round runners (the round job and
# the always-on rounds worker) into POOL_ROUND_SET_ENV_VARS. The single
# argument sets TR_AUCTION_ENABLED (true for the job and for the service in
# live mode; false for the service in dark mode).
#
# Only the round runners enable the operational analytics outbox: their
# heartbeat (job:auction-tick) is recorded through the Store's operational
# outbox and would be dropped without it.
#
# Plain e-mail sender settings for the round runners: these literals must equal
# rollout.sh's TR_AWS_REGION and TR_SES_* entries; a test in
# tests/test_pool_deploy.py holds them to it.
pool_build_round_env() {
  local auction_enabled="${1-}"
  POOL_ROUND_SET_ENV_VARS=""
  if ! pool_build_common_env_vars "$auction_enabled"; then
    return 1
  fi
  local -a round_email_env_vars=(
    "TR_AWS_REGION=us-east-1"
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
  )
  local -a round_env_vars=(
    "${POOL_COMMON_ENV_VARS[@]}"
    # Regional route admission runs at catalog import in the matcher, too.
    "TR_SERVING_REGION=${TR_POOL_REGION}"
    "TR_OPERATIONAL_ANALYTICS_OUTBOX_ENABLED=true"
    "${round_email_env_vars[@]}"
  )
  POOL_ROUND_SET_ENV_VARS="$(pool_join_env_vars "${round_env_vars[@]}")"
}

# Build the --set-secrets value for Pool's round runners into
# POOL_ROUND_SET_SECRETS from a newline-separated Secret Manager inventory,
# and record any absent optional e-mail secrets in
# POOL_MISSING_EMAIL_SECRETS_LIST (empty when both are present).
pool_build_round_secrets() {
  local secret_names="${1-}"
  local -a round_secret_bindings=("$POOL_BASE_SET_SECRETS")
  POOL_MISSING_EMAIL_SECRETS_LIST=""
  if grep -Fxq -- "trustedrouter-aws-access-key-id" <<<"$secret_names"; then
    round_secret_bindings+=("TR_AWS_ACCESS_KEY_ID=trustedrouter-aws-access-key-id:latest")
  else
    POOL_MISSING_EMAIL_SECRETS_LIST="trustedrouter-aws-access-key-id"
  fi
  if grep -Fxq -- "trustedrouter-aws-secret-access-key" <<<"$secret_names"; then
    round_secret_bindings+=("TR_AWS_SECRET_ACCESS_KEY=trustedrouter-aws-secret-access-key:latest")
  else
    if [ -n "$POOL_MISSING_EMAIL_SECRETS_LIST" ]; then
      POOL_MISSING_EMAIL_SECRETS_LIST="${POOL_MISSING_EMAIL_SECRETS_LIST}, trustedrouter-aws-secret-access-key"
    else
      POOL_MISSING_EMAIL_SECRETS_LIST="trustedrouter-aws-secret-access-key"
    fi
  fi
  POOL_ROUND_SET_SECRETS="$(pool_join_comma "${round_secret_bindings[@]}")"
}
