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
# Pool's jobs and schedule run in the exchange database's region, kept separate
# from REGION and TR_PRIMARY_REGION so a control-plane region change cannot move
# them away from the private Cloud SQL instance.
TR_POOL_REGION="${TR_POOL_REGION:-us-central1}"

POOL_SCHEMA_JOB_NAME="trusted-router-pool-schema"
POOL_ROUND_JOB_NAME="trusted-router-pool-round"
POOL_ROUND_SCHEDULER_NAME="trusted-router-pool-round-every-minute"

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
