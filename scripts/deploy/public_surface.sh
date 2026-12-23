#!/usr/bin/env bash
# Deploy the T1 public website beside the legacy combined service.
#
# routed: the origin is reachable only through Google load balancing/private
#         paths and trusts the edge-overwritten client identity header.
#
# Ingress never widens. Every call that sets this service's ingress sets
# PUBLIC_INGRESS (internal-and-cloud-load-balancing), including every recovery
# path. Ingress is a setting of the service, not of a revision, so `all` for
# even a few seconds lets a caller skip the load balancer, reach the serving
# revision directly and choose its own rate-limit identity through the
# client-IP header that revision trusts. A candidate is therefore checked
# through the Cloud Run control plane before it takes traffic (Ready, with its
# minimum instances provisioned), and through the load balancer after each
# region is promoted, with every promoted region rolled back on a failure.
# Known gap: an HTTP probe of the candidate in each region before traffic
# needs a caller Cloud Run counts as internal (a VPC-attached job behind
# Private Google Access, or a load-balancer route to the tag), and neither
# exists yet. A fault that breaks only HTTP, only in a region the runner's
# balancer requests never reach, therefore passes both gates.
# The former companion stage (a direct run.app origin with ingress `all`) is
# retired. tests/test_public_surface_deploy.py fails if any call widens it.

set -euo pipefail

STAGE="${1:-}"
case "$STAGE" in
  routed) ;;
  companion)
    echo "ERROR: the companion stage is retired: it deployed trusted-router-public with ingress all; deploy routed" >&2
    exit 2
    ;;
  *)
    echo "usage: $0 routed" >&2
    exit 2
    ;;
esac

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=scripts/deploy/_lib.sh
source "${SCRIPT_DIR}/_lib.sh"
# shellcheck source=scripts/deploy/_cloud_run_revision_probe.sh
source "${SCRIPT_DIR}/_cloud_run_revision_probe.sh"
source "${SCRIPT_DIR}/deploy_mutex.sh"
# The active-traffic revision resolver and plain-env reader from _lib.sh are
# the only permitted configuration source. Reading latest/template state here
# would copy a rejected revision after rollback and let the two services
# silently diverge.

LEGACY_SERVICE="${TR_LEGACY_SERVICE:-trusted-router}"
PUBLIC_SERVICE="${TR_PUBLIC_SERVICE:-trusted-router-public}"
PUBLIC_RUNTIME_SA="${TR_PUBLIC_RUNTIME_SA:-tr-public@${PROJECT_ID}.iam.gserviceaccount.com}"
PUBLIC_REGIONS="${TR_PUBLIC_REGIONS:-$TR_CONTROL_PLANE_REGIONS}"
PUBLIC_PROBE_ATTEMPTS="${TR_PUBLIC_PROBE_ATTEMPTS:-3}"
PUBLIC_PROBE_RETRY_SECONDS="${TR_PUBLIC_PROBE_RETRY_SECONDS:-2}"
# Control-plane checks (candidate readiness, ingress read-back) poll for up to
# about a minute by default.
PUBLIC_READY_ATTEMPTS="${TR_PUBLIC_READY_ATTEMPTS:-12}"
PUBLIC_READY_RETRY_SECONDS="${TR_PUBLIC_READY_RETRY_SECONDS:-5}"
PUBLIC_CONCURRENCY="${TR_PUBLIC_CONCURRENCY:-16}"
PUBLIC_MIN_INSTANCES="${TR_PUBLIC_MIN_INSTANCES:-2}"
# The only ingress this script ever sets on the public service (see header).
PUBLIC_INGRESS="internal-and-cloud-load-balancing"
PUBLIC_PROBE_TAG="public-revision-probe"
PUBLIC_PROBE_REGION=""
PUBLIC_PROBE_TAG_CLEANUP_REQUIRED=0
PROMOTED_REGIONS=()
PROMOTED_INDEXES=()
CURRENT_REGION_INDEX=""
PUBLIC_DEPLOY_STATE_DIR="${TR_PUBLIC_DEPLOY_STATE_DIR:-${HOME}/.local/state/trusted-router/public-surface}"
PROMOTION_MARKER="${PUBLIC_DEPLOY_STATE_DIR}/${PUBLIC_SERVICE}.promotion-in-flight"
PROMOTION_HISTORY="${PUBLIC_DEPLOY_STATE_DIR}/${PUBLIC_SERVICE}.promotion-history"
IN_FLIGHT_REGION=""
IN_FLIGHT_OLD_REVISION=""
IN_FLIGHT_NEW_REVISION=""
IN_FLIGHT_OLD_INGRESS=""
IN_FLIGHT_PHASE=""
HISTORY_REGIONS=()
HISTORY_OLD_REVISIONS=()
HISTORY_NEW_REVISIONS=()
HISTORY_OLD_INGRESSES=()

for numeric_setting in PUBLIC_CONCURRENCY PUBLIC_MIN_INSTANCES PUBLIC_READY_ATTEMPTS; do
  numeric_value="${!numeric_setting}"
  if ! [[ "$numeric_value" =~ ^[1-9][0-9]*$ ]]; then
    echo "ERROR: ${numeric_setting} must be a positive integer" >&2
    exit 1
  fi
done
if ! [[ "$PUBLIC_READY_RETRY_SECONDS" =~ ^[0-9]+$ ]]; then
  echo "ERROR: PUBLIC_READY_RETRY_SECONDS must be a non-negative integer" >&2
  exit 1
fi

cleanup_public_probe_tag() {
  [ "$PUBLIC_PROBE_TAG_CLEANUP_REQUIRED" -eq 1 ] || return 0
  if cloud_run_probe_tag_remove \
      "$PUBLIC_SERVICE" "$PUBLIC_PROBE_REGION" "$PROJECT_ID" "$PUBLIC_PROBE_TAG"; then
    PUBLIC_PROBE_TAG_CLEANUP_REQUIRED=0
    PUBLIC_PROBE_REGION=""
    return 0
  fi
  log "CRITICAL: ${PUBLIC_PROBE_TAG} cleanup remains required in ${PUBLIC_PROBE_REGION}"
  return 1
}

# Marker: region, previous revision, candidate (or none), the ingress captured
# before the region started, and the phase. The ingress column and the
# "ingress-armed" phase name keep the format an earlier version of this script
# wrote while it widened ingress, so a marker or history it left behind still
# parses and is recovered. Recovery never restores the recorded ingress: it
# sets PUBLIC_INGRESS. "ingress-armed" now means a candidate deploy is armed
# and no traffic has moved; "promotion-armed" means traffic may have moved.
read_promotion_marker() {
  if [ ! -e "$PROMOTION_MARKER" ]; then
    return 1
  fi
  if [ ! -s "$PROMOTION_MARKER" ]; then
    echo "ERROR: promotion marker ${PROMOTION_MARKER} is empty; operator attention is required" >&2
    return 2
  fi
  local extra=""
  IFS=$'\t' read -r IN_FLIGHT_REGION IN_FLIGHT_OLD_REVISION \
    IN_FLIGHT_NEW_REVISION IN_FLIGHT_OLD_INGRESS IN_FLIGHT_PHASE extra \
    <"$PROMOTION_MARKER" || true
  if [ -n "$extra" ] || [ "$(wc -l <"$PROMOTION_MARKER")" -ne 1 ] || \
     [ -z "$IN_FLIGHT_REGION" ] || \
     [[ "$IN_FLIGHT_OLD_REVISION" != "${PUBLIC_SERVICE}-"* ]] || \
     { [ "$IN_FLIGHT_NEW_REVISION" != "none" ] && \
       [[ "$IN_FLIGHT_NEW_REVISION" != "${PUBLIC_SERVICE}-"* ]]; } || \
     { [ "$IN_FLIGHT_OLD_INGRESS" != "all" ] && \
       [ "$IN_FLIGHT_OLD_INGRESS" != "internal-and-cloud-load-balancing" ]; } || \
     { [ "$IN_FLIGHT_PHASE" != "ingress-armed" ] && \
       [ "$IN_FLIGHT_PHASE" != "promotion-armed" ]; } || \
     { [ "$IN_FLIGHT_PHASE" = "ingress-armed" ] && \
       [ "$IN_FLIGHT_NEW_REVISION" != "none" ]; } || \
     { [ "$IN_FLIGHT_PHASE" = "promotion-armed" ] && \
       [ "$IN_FLIGHT_NEW_REVISION" = "none" ]; }; then
    echo "ERROR: promotion marker ${PROMOTION_MARKER} is malformed; operator attention is required" >&2
    return 2
  fi
  return 0
}

write_promotion_marker() {
  local region="$1"
  local old_revision="$2"
  local new_revision="$3"
  local old_ingress="$4"
  local phase="$5"
  python3 - "$PROMOTION_MARKER" "$region" "$old_revision" "$new_revision" \
      "$old_ingress" "$phase" <<'PY'
import os
import pathlib
import tempfile
import sys

path = pathlib.Path(sys.argv[1])
path.parent.mkdir(parents=True, exist_ok=True)
payload = "\t".join(sys.argv[2:]) + "\n"
descriptor, temporary_name = tempfile.mkstemp(
    dir=path.parent, prefix=f".{path.name}.", suffix=".tmp"
)
temporary = pathlib.Path(temporary_name)
try:
    with os.fdopen(descriptor, "w") as handle:
        os.fchmod(handle.fileno(), 0o600)
        handle.write(payload)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)
    directory_fd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)
finally:
    temporary.unlink(missing_ok=True)
PY
}

arm_candidate_recovery() {
  local region="$1"
  local old_revision="$2"
  local old_ingress="$3"
  if ! write_promotion_marker \
      "$region" "$old_revision" none "$old_ingress" ingress-armed || \
     ! read_promotion_marker; then
    echo "ERROR: could not read back durable candidate recovery marker ${PROMOTION_MARKER}" >&2
    return 1
  fi
  log "armed candidate recovery for ${PUBLIC_SERVICE}/${IN_FLIGHT_REGION}; serving=${IN_FLIGHT_OLD_REVISION}"
}

arm_promotion() {
  local region="$1"
  local old_revision="$2"
  local new_revision="$3"
  local old_ingress="$4"
  if ! read_promotion_marker || \
     [ "$IN_FLIGHT_PHASE" != "ingress-armed" ] || \
     [ "$IN_FLIGHT_REGION" != "$region" ] || \
     [ "$IN_FLIGHT_OLD_REVISION" != "$old_revision" ] || \
     [ "$IN_FLIGHT_OLD_INGRESS" != "$old_ingress" ] || \
     ! write_promotion_marker \
       "$region" "$old_revision" "$new_revision" "$old_ingress" promotion-armed || \
     ! read_promotion_marker; then
    echo "ERROR: could not durably record promotion intent in ${PROMOTION_MARKER}" >&2
    return 1
  fi
  PROMOTED_REGIONS+=("$IN_FLIGHT_REGION")
  log "armed promotion recovery for ${PUBLIC_SERVICE}/${IN_FLIGHT_REGION}: ${IN_FLIGHT_OLD_REVISION} -> ${IN_FLIGHT_NEW_REVISION}"
}

clear_promotion_marker() {
  rm -f "$PROMOTION_MARKER"
}

read_promotion_history() {
  HISTORY_REGIONS=()
  HISTORY_OLD_REVISIONS=()
  HISTORY_NEW_REVISIONS=()
  HISTORY_OLD_INGRESSES=()
  [ -e "$PROMOTION_HISTORY" ] || return 1
  [ -s "$PROMOTION_HISTORY" ] || {
    echo "ERROR: promotion history ${PROMOTION_HISTORY} is empty; operator attention is required" >&2
    return 2
  }
  local region old_revision new_revision old_ingress extra seen="," count=0
  while IFS=$'\t' read -r region old_revision new_revision old_ingress extra; do
    if [ -n "$extra" ] || [ -z "$region" ] || \
       [[ "$old_revision" != "${PUBLIC_SERVICE}-"* ]] || \
       [[ "$new_revision" != "${PUBLIC_SERVICE}-"* ]] || \
       { [ "$old_ingress" != all ] && \
         [ "$old_ingress" != internal-and-cloud-load-balancing ]; } || \
       [[ "$seen" == *",${region},"* ]]; then
      echo "ERROR: promotion history ${PROMOTION_HISTORY} is malformed; operator attention is required" >&2
      return 2
    fi
    HISTORY_REGIONS+=("$region")
    HISTORY_OLD_REVISIONS+=("$old_revision")
    HISTORY_NEW_REVISIONS+=("$new_revision")
    HISTORY_OLD_INGRESSES+=("$old_ingress")
    seen+="${region},"
    count=$((count + 1))
  done <"$PROMOTION_HISTORY"
  [ "$count" -gt 0 ]
}

record_promotion_history() {
  python3 - "$PROMOTION_HISTORY" "$1" "$2" "$3" "$4" <<'PY'
import os
import pathlib
import sys
import tempfile

path = pathlib.Path(sys.argv[1])
path.parent.mkdir(parents=True, exist_ok=True)
record = "\t".join(sys.argv[2:])
lines = []
if path.exists():
    lines = [line for line in path.read_text().splitlines() if line.split("\t", 1)[0] != sys.argv[2]]
lines.append(record)
fd, temporary_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
temporary = pathlib.Path(temporary_name)
try:
    with os.fdopen(fd, "w") as handle:
        os.fchmod(handle.fileno(), 0o600)
        handle.write("\n".join(lines) + "\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)
    directory_fd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)
finally:
    temporary.unlink(missing_ok=True)
PY
  read_promotion_history >/dev/null
}

clear_promotion_history() {
  python3 - "$PROMOTION_HISTORY" <<'PY'
import os
import pathlib
import sys

path = pathlib.Path(sys.argv[1])
if path.exists():
    path.unlink()
    directory_fd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)
PY
}

# Recovery restores traffic only. It also sets PUBLIC_INGRESS, which is a no-op
# for anything this version deployed and narrows a service that an earlier,
# widening version of this script left open. It never restores a recorded
# `all`, including a region that started from the retired companion stage.
restore_promotion_history() {
  local history_status=0 restore_failed=0 index region old_revision
  read_promotion_history || history_status=$?
  [ "$history_status" -ne 1 ] || return 0
  [ "$history_status" -eq 0 ] || return 1
  for index in "${!HISTORY_REGIONS[@]}"; do
    region="${HISTORY_REGIONS[$index]}"
    old_revision="${HISTORY_OLD_REVISIONS[$index]}"
    if ! redact_addresses --stderr gc run services update-traffic "$PUBLIC_SERVICE" --region "$region" \
        --to-revisions="${old_revision}=100" --quiet >/dev/null; then
      echo "CRITICAL: restore traffic with: gcloud --project ${PROJECT_ID} run services update-traffic ${PUBLIC_SERVICE} --region ${region} --to-revisions=${old_revision}=100 --quiet" >&2
      restore_failed=1
    fi
    if ! redact_addresses --stderr gc run services update "$PUBLIC_SERVICE" --region "$region" \
        --ingress "$PUBLIC_INGRESS" --quiet >/dev/null; then
      echo "CRITICAL: restrict ingress with: gcloud --project ${PROJECT_ID} run services update ${PUBLIC_SERVICE} --region ${region} --ingress ${PUBLIC_INGRESS} --quiet" >&2
      restore_failed=1
    fi
  done
  if [ "$restore_failed" -eq 0 ]; then
    clear_promotion_history
    return 0
  fi
  return 1
}

restore_in_flight_promotion() {
  local marker_status=0
  read_promotion_marker || marker_status=$?
  case "$marker_status" in
    0) ;;
    1) return 0 ;;
    *) return 1 ;;
  esac
  local restore_failed=0
  if [ "$IN_FLIGHT_PHASE" = "promotion-armed" ]; then
    echo "CRITICAL: interrupted during promotion of ${PUBLIC_SERVICE}/${IN_FLIGHT_REGION} from ${IN_FLIGHT_OLD_REVISION} to ${IN_FLIGHT_NEW_REVISION}" >&2
    if redact_addresses --stderr gc run services update-traffic "$PUBLIC_SERVICE" \
        --region "$IN_FLIGHT_REGION" \
        --to-revisions="${IN_FLIGHT_OLD_REVISION}=100" \
        --quiet >/dev/null; then
      echo "CRITICAL: restored interrupted region ${IN_FLIGHT_REGION} to ${IN_FLIGHT_OLD_REVISION}" >&2
    else
      echo "CRITICAL: automatic traffic restore failed. Run exactly: gcloud --project ${PROJECT_ID} run services update-traffic ${PUBLIC_SERVICE} --region ${IN_FLIGHT_REGION} --to-revisions=${IN_FLIGHT_OLD_REVISION}=100 --quiet" >&2
      restore_failed=1
    fi
  else
    echo "CRITICAL: interrupted before traffic promotion of ${PUBLIC_SERVICE}/${IN_FLIGHT_REGION}; no traffic moved" >&2
  fi
  if ! redact_addresses --stderr gc run services update "$PUBLIC_SERVICE" \
      --region "$IN_FLIGHT_REGION" \
      --ingress "$PUBLIC_INGRESS" \
      --quiet >/dev/null; then
    echo "CRITICAL: automatic ingress restriction failed. Run exactly: gcloud --project ${PROJECT_ID} run services update ${PUBLIC_SERVICE} --region ${IN_FLIGHT_REGION} --ingress ${PUBLIC_INGRESS} --quiet" >&2
    restore_failed=1
  fi
  if [ "$restore_failed" -eq 0 ]; then
    clear_promotion_marker
    return 0
  fi
  return 1
}

handle_public_signal() {
  local status="$1" restore_current_traffic=1
  trap - INT TERM
  if [ -n "$CURRENT_REGION_INDEX" ] && \
     declare -F fail_routed_region >/dev/null; then
    if read_promotion_marker; then
      if [ "$IN_FLIGHT_PHASE" = "promotion-armed" ]; then
        echo "CRITICAL: interrupted during promotion of ${PUBLIC_SERVICE}/${IN_FLIGHT_REGION} from ${IN_FLIGHT_OLD_REVISION} to ${IN_FLIGHT_NEW_REVISION}" >&2
      else
        echo "CRITICAL: interrupted before traffic promotion of ${PUBLIC_SERVICE}/${IN_FLIGHT_REGION}; no traffic moved" >&2
        restore_current_traffic=0
      fi
    fi
    fail_routed_region "$CURRENT_REGION_INDEX" "<signal>" "interrupted by signal" \
      "$status" "$restore_current_traffic"
  fi
  restore_in_flight_promotion || true
  cleanup_public_probe_tag || true
  exit "$status"
}

finish_public_rollout() {
  local status=$?
  trap '' INT TERM
  trap - EXIT
  cleanup_public_probe_tag || status=1
  if [ "${DEPLOY_MUTEX_SCOPE_OWNS_LOCK:-0}" -eq 1 ]; then
    deploy_mutex_finish "$status" || status=1
  fi
  exit "$status"
}
trap finish_public_rollout EXIT
trap 'handle_public_signal 130' INT
trap 'handle_public_signal 143' TERM
export TR_DEPLOY_MUTEX_CLOUD=gcp
export TR_DEPLOY_COMPONENT=public-surface
if [ -z "${TR_DEPLOY_MUTEX_OPERATION:-}" ]; then deploy_mutex_acquire; fi
deploy_mutex_assert

# active_revision_json uses SERVICE by design. Point it at the legacy service
# only while capturing the exact 100%-traffic revision.
# shellcheck disable=SC2034
SERVICE="$LEGACY_SERVICE"
if ! LEGACY_REVISION_JSON="$(
  active_revision_json "$TR_PRIMARY_REGION" false
)"; then
  echo "ERROR: cannot derive public configuration from the active legacy revision" >&2
  exit 1
fi

legacy_env_required() {
  local name="$1"
  local value
  if ! value="$(revision_env "$LEGACY_REVISION_JSON" "$name" "__missing__")" || \
     [ "$value" = "__missing__" ] || [ -z "$value" ]; then
    echo "ERROR: active ${LEGACY_SERVICE} revision lacks required plain env ${name}" >&2
    return 1
  fi
  printf '%s\n' "$value"
}

legacy_has_secret_binding() {
  local name="$1"
  python3 -c '
import json
import sys

revision = json.load(sys.stdin)
name = sys.argv[1]
matches = [
    item
    for item in revision.get("spec", {}).get("containers", [{}])[0].get("env", [])
    if item.get("name") == name
]
if len(matches) != 1:
    raise SystemExit(1)
ref = matches[0].get("valueFrom", {}).get("secretKeyRef", {})
raise SystemExit(0 if ref.get("name") and ref.get("key") else 1)
' "$name" <<<"$LEGACY_REVISION_JSON"
}

LEGACY_IMAGE="$(python3 -c '
import json
import sys

revision = json.load(sys.stdin)
containers = revision.get("spec", {}).get("containers", [])
if len(containers) != 1 or not containers[0].get("image"):
    raise SystemExit("active legacy revision must contain exactly one image")
print(containers[0]["image"])
' <<<"$LEGACY_REVISION_JSON")"

PUBLIC_RELEASE="$(legacy_env_required TR_RELEASE)"
PUBLIC_SOURCE="$PUBLIC_RELEASE"
if [ -n "${TR_PUBLIC_DOCS_MANIFEST:-}" ]; then
  # A normal deploy still follows the API image. The docs lane must prove
  # identical runtime inputs against every serving API/public revision first.
  if ! docs_candidate="$(python3 -m scripts.deploy.public_docs candidate)"; then
    echo 'ERROR: docs-only source/image qualification failed' >&2
    exit 1
  fi
  read -r PUBLIC_SOURCE LEGACY_IMAGE <<<"$docs_candidate"
fi

GOOGLE_OAUTH_AVAILABLE=false
if legacy_has_secret_binding TR_GOOGLE_CLIENT_ID && \
   legacy_has_secret_binding TR_GOOGLE_CLIENT_SECRET; then
  GOOGLE_OAUTH_AVAILABLE=true
fi
GITHUB_OAUTH_AVAILABLE=false
if legacy_has_secret_binding TR_GITHUB_CLIENT_ID && \
   legacy_has_secret_binding TR_GITHUB_CLIENT_SECRET; then
  GITHUB_OAUTH_AVAILABLE=true
fi

# Bigtable analytics are retired (2026-09-28): this surface follows a
# control-plane revision that already runs spanner-clickhouse. An older
# legacy revision means the control plane deploys first.
STORAGE_BACKEND="$(legacy_env_required TR_STORAGE_BACKEND)"
case "$STORAGE_BACKEND" in
  spanner-clickhouse) ;;
  *)
    echo "ERROR: active legacy revision still runs TR_STORAGE_BACKEND=${STORAGE_BACKEND}; Bigtable analytics are retired, deploy the control plane first" >&2
    exit 1
    ;;
esac

# Safe only because ingress stays PUBLIC_INGRESS: the load balancer overwrites
# the client-IP header on every request that reaches this service.
RATE_LIMIT_CLIENT_IP_MODE=edge_header

# The serving path users take. Cloud CDN fronts the public backend and keys its
# cache on the query string, so each smoke request carries a fresh one and is
# answered by a serving revision, not by the cache.
PUBLIC_LB_HOST="$(legacy_env_required TR_TRUSTED_DOMAIN)"
if ! [[ "$PUBLIC_LB_HOST" =~ ^[a-z0-9]([a-z0-9.-]*[a-z0-9])?$ ]]; then
  echo "ERROR: TR_TRUSTED_DOMAIN=${PUBLIC_LB_HOST} is not a host name" >&2
  exit 1
fi
PUBLIC_LB_BASE_URL="https://${PUBLIC_LB_HOST}"
# Names shared with public_surface_edge.sh.
PUBLIC_BACKEND="${TR_PUBLIC_BACKEND:-trusted-router-public-backend}"
PUBLIC_URL_MAP="${TR_PUBLIC_URL_MAP:-trusted-router-control-map}"
PUBLIC_PATHS=(/ /status.json /robots.txt)
if [ -n "${TR_PUBLIC_DOCS_MANIFEST:-}" ]; then
  PUBLIC_PATHS+=(/docs /about /blog /static/homepage/application.css /static/homepage/components.css /health /ready)
fi

ENV_VARS=(
  "TR_ENVIRONMENT=production"
  "TR_SERVICE_SURFACE=public"
  "TR_GIFT_CARD_SALES_ENABLED=$(revision_env "$LEGACY_REVISION_JSON" TR_GIFT_CARD_SALES_ENABLED false)"
  "TR_JUICE_DESIGNS_ENABLED=$(revision_env "$LEGACY_REVISION_JSON" TR_JUICE_DESIGNS_ENABLED 0)"
  # Pool's public pages are up exactly while the control plane runs Pool. This
  # service gets none of Pool's other settings.
  "TR_AUCTION_DOCS_ENABLED=$(revision_env "$LEGACY_REVISION_JSON" TR_AUCTION_ENABLED false)"
  # The fleet page, which this service serves, lists the heartbeat of the settle
  # follow-ups' drain exactly while the control plane runs that drain: a process
  # reads the heartbeat only with this setting (main.py). This surface runs no
  # drain and makes no check.
  "TR_FASTPATH_SETTLE_FOLLOWUPS=$(revision_env "$LEGACY_REVISION_JSON" TR_FASTPATH_SETTLE_FOLLOWUPS false)"
  "TR_RELEASE=${PUBLIC_RELEASE}"
  # The public trust document still identifies the unchanged API release.
  # This separate deployment metadata identifies the website's own image.
  "TR_PUBLIC_SOURCE_COMMIT=${PUBLIC_SOURCE}"
  "TR_TRUSTED_DOMAIN=$(legacy_env_required TR_TRUSTED_DOMAIN)"
  "TR_TRUSTED_DOMAIN_ALIASES=$(legacy_env_required TR_TRUSTED_DOMAIN_ALIASES)"
  "TR_API_BASE_URL=$(legacy_env_required TR_API_BASE_URL)"
  "TR_SUPPORT_EMAIL=$(legacy_env_required TR_SUPPORT_EMAIL)"
  "TR_GCP_PROJECT_ID=$(legacy_env_required TR_GCP_PROJECT_ID)"
  "TR_REGIONS=$(legacy_env_required TR_REGIONS)"
  "TR_PRIMARY_REGION=$(legacy_env_required TR_PRIMARY_REGION)"
  # Capability metadata only. The public service never gets the probe key
  # or internal billing token, but must display the separately scheduled jobs.
  "TR_SYNTHETIC_STATUS_PROBE_TYPES=gateway_authorize,gateway_settle,provider_fallback,openai_sdk_pong,responses_pong,confidential_alias_pong,trusted_alias_pong"
  "TR_STORAGE_BACKEND=${STORAGE_BACKEND}"
  "TR_SPANNER_INSTANCE_ID=$(legacy_env_required TR_SPANNER_INSTANCE_ID)"
  "TR_SPANNER_DATABASE_ID=$(legacy_env_required TR_SPANNER_DATABASE_ID)"
  "TR_SPANNER_POOL_SIZE=$(legacy_env_required TR_SPANNER_POOL_SIZE)"
  # Pin the Spanner client's read-write session model explicitly (the 3.69
  # client defaults this to true). An orphaned read-write transaction on a
  # multiplexed session is not invalidated by the session's next transaction,
  # so run_in_transaction_with_retry rolls back deterministic API failures
  # itself (storage_gcp_io.py). Keep this a decision, not a client default.
  "GOOGLE_CLOUD_SPANNER_MULTIPLEXED_SESSIONS_FOR_RW=true"
  # spanner-clickhouse is validated together with typed generation records
  # and the analytics outboxes; the public store only reads them, but the
  # process refuses to boot without the same declaration as the control plane.
  "TR_GENERATION_RECORDS_ENABLED=$(legacy_env_required TR_GENERATION_RECORDS_ENABLED)"
  "TR_REQUEST_RECORD_WRITE_MODE=$(legacy_env_required TR_REQUEST_RECORD_WRITE_MODE)"
  "TR_SETTLE_OUTBOX_ENABLED=$(legacy_env_required TR_SETTLE_OUTBOX_ENABLED)"
  "TR_ANALYTICS_OUTBOX_ENABLED=$(legacy_env_required TR_ANALYTICS_OUTBOX_ENABLED)"
  # The public surface serves /status.json, whose analytics section reports
  # outbox freshness. Without this flag the store is built with NO outbox
  # object, the page publishes reason=not_configured, and stage (c) of
  # verify-cloud-complete fails on every deploy — which is exactly what
  # happened when this service took over the domain (#742). The API service
  # does the enqueueing; this flag only lets the public store SEE the outbox
  # to read the oldest undelivered row.
  "TR_OPERATIONAL_ANALYTICS_OUTBOX_ENABLED=true"
  "TR_ENABLE_LIVE_PROVIDERS=false"
  "TR_GOOGLE_OAUTH_LOGIN_AVAILABLE=${GOOGLE_OAUTH_AVAILABLE}"
  "TR_GITHUB_OAUTH_LOGIN_AVAILABLE=${GITHUB_OAUTH_AVAILABLE}"
  "TR_RATE_LIMIT_CLIENT_IP_MODE=${RATE_LIMIT_CLIENT_IP_MODE}"
  "TR_TRUST_GCP_SOURCE_COMMIT=$(legacy_env_required TR_TRUST_GCP_SOURCE_COMMIT)"
  "TR_TRUST_GCP_IMAGE_REFERENCE=$(legacy_env_required TR_TRUST_GCP_IMAGE_REFERENCE)"
  "TR_TRUST_GCP_IMAGE_DIGEST=$(legacy_env_required TR_TRUST_GCP_IMAGE_DIGEST)"
  "TR_TRUST_GCP_RELEASE_URL=$(legacy_env_required TR_TRUST_GCP_RELEASE_URL)"
  "TR_TRUST_GCP_RELEASE_FALLBACK_URLS=$(legacy_env_required TR_TRUST_GCP_RELEASE_FALLBACK_URLS)"
  "TR_TRUST_AWS_RELEASE_URL=$(legacy_env_required TR_TRUST_AWS_RELEASE_URL)"
  "TR_TRUST_AZURE_RELEASE_URL=$(legacy_env_required TR_TRUST_AZURE_RELEASE_URL)"
)

SECRET_ENVS=(
  "TR_ATTRIBUTION_COOKIE_KEY=trustedrouter-attribution-cookie-key:latest"
  "TR_SENTRY_DSN=trustedrouter-sentry-dsn:latest"
)
# Analytics reads come from ClickHouse alone (Bigtable retired 2026-09-28):
# the read credentials and the VPC egress that reaches the private ClickHouse
# address are unconditional.
ENV_VARS+=(
  "TR_OPERATIONAL_ANALYTICS_CLICKHOUSE_URL=$(legacy_env_required TR_OPERATIONAL_ANALYTICS_CLICKHOUSE_URL)"
  "TR_OPERATIONAL_ANALYTICS_CLICKHOUSE_USER=$(legacy_env_required TR_OPERATIONAL_ANALYTICS_CLICKHOUSE_USER)"
  "TR_OPERATIONAL_ANALYTICS_CLICKHOUSE_DATABASE=$(legacy_env_required TR_OPERATIONAL_ANALYTICS_CLICKHOUSE_DATABASE)"
)
SECRET_ENVS+=(
  "TR_OPERATIONAL_ANALYTICS_CLICKHOUSE_PASSWORD=trustedrouter-clickhouse-control-read-password:latest"
)
NETWORK_ARGS=(
  --network "${TR_CLOUD_RUN_NETWORK:-default}"
  --subnet "${TR_CLOUD_RUN_SUBNET:-default}"
  --vpc-egress private-ranges-only
)

SET_ENV_VARS="$(IFS='|'; echo "^|^${ENV_VARS[*]}")"
SET_SECRETS="$(IFS=,; echo "${SECRET_ENVS[*]}")"

print_runtime_sa_bootstrap() {
  cat >&2 <<EOF
Owner action required (do not grant these to the deploy identity):
  gcloud iam service-accounts create tr-public --project=${PROJECT_ID}
  gcloud spanner databases add-iam-policy-binding $(legacy_env_required TR_SPANNER_DATABASE_ID) --instance=$(legacy_env_required TR_SPANNER_INSTANCE_ID) --project=${PROJECT_ID} --member=serviceAccount:${PUBLIC_RUNTIME_SA} --role=roles/spanner.databaseReader
  gcloud projects add-iam-policy-binding ${PROJECT_ID} --member=serviceAccount:${PUBLIC_RUNTIME_SA} --role=roles/serviceusage.serviceUsageConsumer
  gcloud secrets add-iam-policy-binding trustedrouter-attribution-cookie-key --project=${PROJECT_ID} --member=serviceAccount:${PUBLIC_RUNTIME_SA} --role=roles/secretmanager.secretAccessor
  gcloud secrets add-iam-policy-binding trustedrouter-sentry-dsn --project=${PROJECT_ID} --member=serviceAccount:${PUBLIC_RUNTIME_SA} --role=roles/secretmanager.secretAccessor
  gcloud secrets add-iam-policy-binding trustedrouter-clickhouse-control-read-password --project=${PROJECT_ID} --member=serviceAccount:${PUBLIC_RUNTIME_SA} --role=roles/secretmanager.secretAccessor
EOF
}

# Every preflight precedes the first Cloud Run mutation. The owner creates the
# least-privilege identity and grants; this deploy path only consumes it.
if ! gc iam service-accounts describe "$PUBLIC_RUNTIME_SA" >/dev/null 2>&1; then
  echo "ERROR: required public runtime service account ${PUBLIC_RUNTIME_SA} does not exist" >&2
  print_runtime_sa_bootstrap
  exit 1
fi
for secret_binding in "${SECRET_ENVS[@]}"; do
  secret_ref="${secret_binding#*=}"
  secret_name="${secret_ref%%:*}"
  if ! gc secrets describe "$secret_name" >/dev/null 2>&1; then
    echo "ERROR: required public secret ${secret_name} does not exist" >&2
    print_runtime_sa_bootstrap
    exit 1
  fi
done
if ! gc artifacts docker images describe "$LEGACY_IMAGE" >/dev/null 2>&1; then
  echo "ERROR: active legacy image ${LEGACY_IMAGE} is not readable" >&2
  exit 1
fi

# The load-balancer smoke checks the candidates only if the balancer sends
# every smoke path on PUBLIC_LB_HOST to this service. Resolve each path in the
# live URL map the way the balancer does (host rule, then the longest path
# rule, else the matcher's default) and refuse anything that reaches another
# backend or that this simple resolution cannot follow.
if ! url_map_json="$(gc compute url-maps describe "$PUBLIC_URL_MAP" --global --format=json)" || \
   ! python3 -c '
import json
import sys

host, backend = sys.argv[1], sys.argv[2]
paths = sys.argv[3:]
url_map = json.load(sys.stdin)

# Host precedence: an exact host, then the longest matching wildcard such as
# "*.example.com" or "*-x.example.com", then the bare "*".
def host_rank(pattern):
    if pattern == host:
        return (2, len(pattern))
    if pattern == "*":
        return (0, 0)
    if pattern.startswith("*") and host.endswith(pattern[1:]) and len(host) > len(pattern) - 1:
        return (1, len(pattern))
    return None

best_rank, matcher_name = None, None
for rule in url_map.get("hostRules", []):
    for pattern in rule.get("hosts", []):
        rank = host_rank(pattern)
        if rank is not None and (best_rank is None or rank > best_rank):
            best_rank, matcher_name = rank, rule["pathMatcher"]
scope, default, rules = url_map, url_map.get("defaultService", ""), []
if matcher_name is not None:
    matches = [m for m in url_map.get("pathMatchers", []) if m.get("name") == matcher_name]
    if len(matches) != 1:
        raise SystemExit(f"host {host} names path matcher {matcher_name!r}, which is not unique")
    scope = matches[0]
    default, rules = scope.get("defaultService", ""), scope.get("pathRules", [])
if any(scope.get(key) for key in ("routeRules", "defaultRouteAction", "defaultUrlRedirect")):
    raise SystemExit(f"routing for {host} uses route rules, route actions or redirects, which this check cannot follow")

def service_for(path):
    best, best_rank = None, (-1, -1)
    for rule in rules:
        for pattern in rule.get("paths", []):
            if pattern.endswith("/*"):
                rank = (len(pattern) - 1, 0) if path.startswith(pattern[:-1]) else None
            else:
                rank = (len(pattern), 1) if path == pattern else None
            if rank is not None and rank > best_rank:
                best, best_rank = rule, rank
    if best is None:
        return default
    if best.get("routeAction") or best.get("urlRedirect"):
        return "<route action or redirect>"
    return best.get("service", "")

def short(service):
    return service.rsplit("/", 1)[-1] or "<none>"

wrong = [
    path + " -> " + short(service_for(path))
    for path in paths
    if not service_for(path).endswith("/backendServices/" + backend)
]
if wrong:
    raise SystemExit(f"smoke paths on {host} do not reach {backend}: " + ", ".join(wrong))
' "$PUBLIC_LB_HOST" "$PUBLIC_BACKEND" "${PUBLIC_PATHS[@]}" <<<"$url_map_json"; then
  echo "ERROR: cannot show that ${PUBLIC_URL_MAP} sends the smoke paths on ${PUBLIC_LB_HOST} to ${PUBLIC_BACKEND}; refusing to deploy" >&2
  exit 1
fi

IFS=',' read -ra TARGET_REGIONS <<<"$PUBLIC_REGIONS"
if [ "${#TARGET_REGIONS[@]}" -ne 4 ]; then
  echo "ERROR: TR_PUBLIC_REGIONS must name the four production regions" >&2
  exit 1
fi
for target in "${TARGET_REGIONS[@]}"; do
  [ -n "$target" ] || {
    echo "ERROR: TR_PUBLIC_REGIONS contains an empty region" >&2
    exit 1
  }
done

ORIGINAL_REVISIONS=()
ORIGINAL_INGRESSES=()
ORIGINAL_PROBE_REVISIONS=()
ORIGINAL_RATE_LIMIT_MODES=()
capture_serving_state() {
  # Resolve every serving revision before the first mutation. The existing
  # helper rejects split or ambiguous traffic and describes the traffic-taking
  # revision rather than trusting latestReady/latestCreated state.
  # shellcheck disable=SC2034  # consumed by active_revision_json
  SERVICE="$PUBLIC_SERVICE"
  marker_status=0
  read_promotion_marker || marker_status=$?
  history_status=0
  read_promotion_history || history_status=$?
  if [ "$marker_status" -eq 0 ] || [ "$history_status" -eq 0 ]; then
    echo "CRITICAL: interrupted public promotion state found; restoring every recorded region" >&2
    restore_in_flight_promotion || exit 1
    restore_promotion_history || exit 1
  elif [ "$marker_status" -ne 1 ] || [ "$history_status" -ne 1 ]; then
    exit 1
  fi
  for target in "${TARGET_REGIONS[@]}"; do
    if ! active_json="$(active_revision_json "$target" false)"; then
      echo "ERROR: cannot capture the serving public revision in ${target}" >&2
      exit 1
    fi
    active_public_source="$(revision_env "$active_json" TR_PUBLIC_SOURCE_COMMIT "")"
    if [ -n "$active_public_source" ] && [ "$active_public_source" != "$PUBLIC_SOURCE" ]; then
      # This lives in the script, not just its workflow: manual deploys must
      # not overwrite docs that intentionally lead the API image.
      python3 -m scripts.deploy.public_docs guard-source \
        --source "$active_public_source" --target "$PUBLIC_SOURCE"
    fi
    if ! active_revision="$(python3 -c '
import json
import sys

name = json.load(sys.stdin).get("metadata", {}).get("name")
if not isinstance(name, str) or not name:
    raise SystemExit("active revision has no metadata.name")
print(name)
' <<<"$active_json")"; then
      echo "ERROR: cannot identify the serving public revision in ${target}" >&2
      exit 1
    fi
    ORIGINAL_REVISIONS+=("$active_revision")
    if ! active_rate_limit_mode="$(revision_env \
        "$active_json" "TR_RATE_LIMIT_CLIENT_IP_MODE" "__missing__")"; then
      echo "ERROR: cannot identify the serving public client-IP mode in ${target}" >&2
      exit 1
    fi
    case "$active_rate_limit_mode" in
      untrusted|edge_header) ;;
      *)
        echo "ERROR: serving public revision in ${target} has unsupported TR_RATE_LIMIT_CLIENT_IP_MODE=${active_rate_limit_mode}" >&2
        exit 1
        ;;
    esac
    ORIGINAL_RATE_LIMIT_MODES+=("$active_rate_limit_mode")
    local describe_status=0
    service_json="$(gc run services describe "$PUBLIC_SERVICE" \
        --region "$target" --format=json 2>/dev/null)" || describe_status=$?
    if [ "$describe_status" -ne 0 ]; then
      echo "ERROR: cannot capture public ingress in ${target} (exit ${describe_status})" >&2
      exit 1
    fi
    if ! service_recovery_state="$(python3 -c '
import json
import sys

service = json.load(sys.stdin)
ingress = service.get("metadata", {}).get("annotations", {}).get(
    "run.googleapis.com/ingress"
)
if ingress not in {"all", "internal-and-cloud-load-balancing"}:
    raise SystemExit(f"unsupported public ingress {ingress!r}")
tagged = [
    item.get("revisionName")
    for item in service.get("status", {}).get("traffic", [])
    if item.get("tag") == "public-revision-probe"
]
if len(tagged) > 1 or (tagged and not tagged[0]):
    raise SystemExit("public revision probe tag is ambiguous")
probe_revision = tagged[0] if tagged else "none"
print(f"{ingress}\t{probe_revision}")
' <<<"$service_json")"; then
      echo "ERROR: cannot identify public ingress and probe state in ${target}" >&2
      exit 1
    fi
    IFS=$'\t' read -r active_ingress active_probe_revision \
      <<<"$service_recovery_state"
    ORIGINAL_INGRESSES+=("$active_ingress")
    ORIGINAL_PROBE_REVISIONS+=("$active_probe_revision")
  done
  cloud_recovery_detected=0
  for index in "${!TARGET_REGIONS[@]}"; do
    target="${TARGET_REGIONS[$index]}"
    active_ingress="${ORIGINAL_INGRESSES[$index]}"
    active_probe_revision="${ORIGINAL_PROBE_REVISIONS[$index]}"
    active_rate_limit_mode="${ORIGINAL_RATE_LIMIT_MODES[$index]}"
    if [ "$active_ingress" = "internal-and-cloud-load-balancing" ] && \
       [ "$active_probe_revision" = "none" ] && \
       [ "$active_rate_limit_mode" = "edge_header" ]; then
      continue
    fi
    # A region still serving a retired companion revision, which does not
    # trust the edge header, is a clean starting state rather than an
    # interrupted rollout, at either ingress: `all` if it was never routed,
    # or PUBLIC_INGRESS once a recovery or a failed deploy narrowed it (a
    # rollback restores the revision, never the recorded `all`). The
    # candidate deploy below holds PUBLIC_INGRESS and nothing widens it back.
    if { [ "$active_ingress" = "all" ] || \
         [ "$active_ingress" = "$PUBLIC_INGRESS" ]; } && \
       [ "$active_probe_revision" = "none" ] && \
       [ "$active_rate_limit_mode" = "untrusted" ]; then
      continue
    fi
    cloud_recovery_detected=1
    echo "ERROR: cloud recovery state detected for ${PUBLIC_SERVICE}/${target}: serving=${ORIGINAL_REVISIONS[$index]}; ingress=${active_ingress}; client-ip-mode=${active_rate_limit_mode}; probe tag ${PUBLIC_PROBE_TAG}=${active_probe_revision}" >&2
    if [ "$active_probe_revision" != "none" ]; then
      echo "Restore before retrying: gcloud --project ${PROJECT_ID} run services update-traffic ${PUBLIC_SERVICE} --region ${target} --remove-tags=${PUBLIC_PROBE_TAG} --quiet" >&2
    fi
    if [ "$active_ingress" != "internal-and-cloud-load-balancing" ]; then
      echo "Restore before retrying: gcloud --project ${PROJECT_ID} run services update ${PUBLIC_SERVICE} --region ${target} --ingress internal-and-cloud-load-balancing --quiet" >&2
    fi
  done
  if [ "$cloud_recovery_detected" -eq 1 ]; then
    exit 1
  fi
}
capture_serving_state

PUBLIC_PROBE_CODE=""
# GET one public path through the load balancer with a fresh query string.
# 0: HTTP 200 with a complete, non-empty body; 1: any other answer; 2: no
# complete transfer after retries. curl's own status counts: a 200 status
# line followed by a timeout or reset (exit 28, 56, ...) is not a pass.
probe_public_path() {
  local path="$1"
  local body_file="$2"
  local attempt=1
  local code url curl_status
  while [ "$attempt" -le "$PUBLIC_PROBE_ATTEMPTS" ]; do
    : >"$body_file"
    url="${PUBLIC_LB_BASE_URL}${path}?tr_deploy_smoke=$(date -u +%s)-$$-${RANDOM}${RANDOM}"
    curl_status=0
    code="$(curl -sS --max-time 15 -o "$body_file" -w '%{http_code}' "$url")" || curl_status=$?
    if [ "$curl_status" -ne 0 ] || [ -z "$code" ] || [ "$code" = 000 ]; then
      PUBLIC_PROBE_CODE="${code:-000} (curl exit ${curl_status})"
      if [ "$attempt" -lt "$PUBLIC_PROBE_ATTEMPTS" ]; then
        log "${PUBLIC_LB_HOST}${path} transport inconclusive (${PUBLIC_PROBE_CODE}); retry ${attempt}/${PUBLIC_PROBE_ATTEMPTS}"
        sleep "$PUBLIC_PROBE_RETRY_SECONDS"
      fi
      attempt=$((attempt + 1))
      continue
    fi
    PUBLIC_PROBE_CODE="$code"
    [ "$code" = 200 ] && [ -s "$body_file" ] && return 0
    return 1
  done
  return 2
}

fail_routed_region() {
  local failed_index="$1" path="$2" reason="$3"
  local exit_status="${4:-1}"
  local restore_current_traffic="${5:-1}"
  local restore_failed=0 index region old_revision service_json active_json active_revision
  local rollback_indexes=("$failed_index") seen=",${failed_index},"
  if [ "${#PROMOTED_INDEXES[@]}" -gt 0 ]; then
    for index in "${PROMOTED_INDEXES[@]}"; do
      if [[ "$seen" != *",${index},"* ]]; then
        rollback_indexes+=("$index")
        seen+="${index},"
      fi
    done
  fi
  for index in "${rollback_indexes[@]}"; do
    region="${TARGET_REGIONS[$index]}"
    old_revision="${ORIGINAL_REVISIONS[$index]}"
    if [ "$index" != "$failed_index" ] || [ "$restore_current_traffic" -eq 1 ]; then
      if ! redact_addresses --stderr gc run services update-traffic "$PUBLIC_SERVICE" --region "$region" \
          --to-revisions="${old_revision}=100" --quiet >/dev/null; then
        restore_failed=1
      fi
    fi
    # Rollback restores traffic, never a recorded `all` (see restore_promotion_history).
    if ! redact_addresses --stderr gc run services update "$PUBLIC_SERVICE" --region "$region" \
        --ingress "$PUBLIC_INGRESS" --quiet >/dev/null; then
      restore_failed=1
    fi
    active_json=""
    active_revision=""
    service_json=""
    active_json="$(active_revision_json "$region" false)" || restore_failed=1
    active_revision="$(python3 -c 'import json,sys; print(json.load(sys.stdin)["metadata"]["name"])' \
      <<<"$active_json")" || restore_failed=1
    [ "$active_revision" = "$old_revision" ] || restore_failed=1
    local describe_status=0
    service_json="$(gc run services describe "$PUBLIC_SERVICE" --region "$region" --format=json 2>/dev/null)" || describe_status=$?
    if [ "$describe_status" -ne 0 ]; then
      echo "ERROR: cannot read service ${PUBLIC_SERVICE} in ${region} (exit ${describe_status})" >&2
      restore_failed=1
    fi
    if ! python3 -c '
import json
import sys
service = json.load(sys.stdin)
actual = service.get("metadata", {}).get("annotations", {}).get("run.googleapis.com/ingress")
raise SystemExit(0 if actual == sys.argv[1] else 1)
' "$PUBLIC_INGRESS" <<<"$service_json"; then
      restore_failed=1
    fi
  done
  if [ "$restore_failed" -eq 0 ]; then
    clear_promotion_marker || restore_failed=1
    clear_promotion_history || restore_failed=1
  fi
  if [ "$restore_failed" -ne 0 ]; then
    echo "CRITICAL: FLEET IS SPLIT OR RESTORE COULD NOT BE VERIFIED; run every command below and verify every region before retrying." >&2
    for index in "${rollback_indexes[@]}"; do
      region="${TARGET_REGIONS[$index]}"
      old_revision="${ORIGINAL_REVISIONS[$index]}"
      echo "CRITICAL: gcloud --project ${PROJECT_ID} run services update-traffic ${PUBLIC_SERVICE} --region ${region} --to-revisions=${old_revision}=100 --quiet" >&2
      echo "CRITICAL: gcloud --project ${PROJECT_ID} run services update ${PUBLIC_SERVICE} --region ${region} --ingress ${PUBLIC_INGRESS} --quiet" >&2
    done
  fi
  region="${TARGET_REGIONS[$failed_index]}"
  echo "ERROR: routed public deploy failed in ${region} at ${path}: ${reason}; rolled back current and all previously promoted regions" >&2
  exit "$exit_status"
}

# Ingress is a setting of the service, not of a revision: the candidate deploy
# is what holds each region at PUBLIC_INGRESS. Read it back before anything
# else touches the region. A failed read is retried; a wrong value stops.
public_ingress_reads_back() {
  local target="$1" attempt=1 value
  until value="$(cloud_run_service_ingress "$PUBLIC_SERVICE" "$target" "$PROJECT_ID")"; do
    [ "$attempt" -lt "$PUBLIC_READY_ATTEMPTS" ] || return 1
    sleep "$PUBLIC_READY_RETRY_SECONDS"
    attempt=$((attempt + 1))
  done
  [ "$value" = "$PUBLIC_INGRESS" ]
}

# The pre-traffic gate, as rollout.sh does for the API service. The probe tag
# activates the candidate's revision minimum without traffic. Its tag URL is
# load-balancer-only like the rest of the service, so it is not an HTTP path
# for this runner. Cloud Run reports Ready once the startup probe passed, and
# MinInstancesProvisioned once the minimum is running.
candidate_capacity_ready() {
  local target="$1" revision="$2" attempt=1
  until cloud_run_revision_capacity_ready \
      "$PUBLIC_SERVICE" "$target" "$PROJECT_ID" "$revision" "$PUBLIC_MIN_INSTANCES"; do
    [ "$attempt" -lt "$PUBLIC_READY_ATTEMPTS" ] || return 1
    log "${PUBLIC_SERVICE}/${target}: ${revision} not yet Ready with ${PUBLIC_MIN_INSTANCES} instances; retry ${attempt}/${PUBLIC_READY_ATTEMPTS}"
    sleep "$PUBLIC_READY_RETRY_SECONDS"
    attempt=$((attempt + 1))
  done
}

# The HTTP gate, after promotion: the public paths through the load balancer,
# the path users take. The balancer answers from the region nearest this
# runner, which may not be the region just promoted, so a failure here rolls
# back every promoted region. After the last region every answer comes from a
# new revision; a fault confined to a region the runner never reaches is left
# to that region's readiness gate.
smoke_through_load_balancer() {
  local index="$1" path probe_status body_file
  # The region already serves the candidate: every way out of this function
  # either passes the smoke or rolls the promoted fleet back.
  if ! body_file="$(mktemp "${TMPDIR:-/tmp}/tr-public-smoke-XXXXXX")"; then
    fail_routed_region "$index" "<smoke>" "could not create the smoke response file"
  fi
  for path in "${PUBLIC_PATHS[@]}"; do
    probe_status=0
    probe_public_path "$path" "$body_file" || probe_status=$?
    if [ "$probe_status" -eq 0 ]; then
      continue
    fi
    rm -f "$body_file"
    if [ "$probe_status" -eq 2 ]; then
      fail_routed_region "$index" "$path" \
        "load-balancer smoke transport inconclusive after bounded retries"
    fi
    fail_routed_region "$index" "$path" \
      "load-balancer smoke expected HTTP 200 with a non-empty body, got ${PUBLIC_PROBE_CODE:-transport-error}"
  done
  rm -f "$body_file"
}

for index in "${!TARGET_REGIONS[@]}"; do
  deploy_mutex_assert
  CURRENT_REGION_INDEX="$index"
  target="${TARGET_REGIONS[$index]}"
  log "deploying ${PUBLIC_SERVICE} (routed) to ${target} from ${LEGACY_IMAGE}"
  deploy_args=(
    --region "$target"
    --image "$LEGACY_IMAGE"
    --allow-unauthenticated
    --port 8080
    # Same process-only liveness budget as rollout.sh; retain TCP startup.
    --liveness-probe 'httpGet.path=/health,httpGet.port=8080,initialDelaySeconds=0,periodSeconds=10,timeoutSeconds=9,failureThreshold=6'
    --ingress "$PUBLIC_INGRESS"
    --service-account "$PUBLIC_RUNTIME_SA"
    --concurrency "$PUBLIC_CONCURRENCY"
    --cpu 1
    --memory 2Gi
    --timeout 60
    --max-instances 20
    --min-instances "$PUBLIC_MIN_INSTANCES"
    "${NETWORK_ARGS[@]}"
    --set-env-vars "$SET_ENV_VARS"
    --set-secrets "$SET_SECRETS"
  )

  old_revision="${ORIGINAL_REVISIONS[$index]}"
  old_ingress="${ORIGINAL_INGRESSES[$index]}"
  if ! arm_candidate_recovery "$target" "$old_revision" "$old_ingress"; then
    echo "ERROR: refusing to deploy a candidate without durable recovery state for ${PUBLIC_SERVICE}/${target}" >&2
    exit 1
  fi
  if ! new_revision="$(redact_addresses -- gc_router_revision run deploy "$PUBLIC_SERVICE" \
      "${deploy_args[@]}" \
      --no-traffic \
      --format 'value(status.latestCreatedRevisionName)' \
      --quiet)"; then
    fail_routed_region "$index" "<deploy>" "no-traffic deploy failed"
  fi
  case "$new_revision" in
    "${PUBLIC_SERVICE}-"*) ;;
    *) fail_routed_region "$index" "<deploy>" "deploy returned no valid new revision" ;;
  esac
  if ! public_ingress_reads_back "$target"; then
    fail_routed_region "$index" "<ingress>" \
      "service ingress did not read back as ${PUBLIC_INGRESS} after the candidate deploy"
  fi

  PUBLIC_PROBE_REGION="$target"
  PUBLIC_PROBE_TAG_CLEANUP_REQUIRED=1
  if ! cloud_run_probe_tag_reconcile \
      "$PUBLIC_SERVICE" "$target" "$PROJECT_ID" "$PUBLIC_PROBE_TAG" "$new_revision"; then
    fail_routed_region "$index" "<probe-tag>" "revision tag is inconclusive"
  fi
  if ! candidate_capacity_ready "$target" "$new_revision"; then
    fail_routed_region "$index" "<readiness>" \
      "${new_revision} did not report Ready with ${PUBLIC_MIN_INSTANCES} instances provisioned"
  fi

  if ! arm_promotion "$target" "$old_revision" "$new_revision" "$old_ingress"; then
    fail_routed_region "$index" \
      "<promotion-marker>" "could not durably record promotion intent"
  fi
  if ! redact_addresses --stderr gc run services update-traffic "$PUBLIC_SERVICE" \
      --region "$target" \
      --to-revisions="${new_revision}=100" \
      --quiet >/dev/null; then
    fail_routed_region "$index" "<promote>" "traffic promotion failed"
  fi
  if ! record_promotion_history \
      "$target" "$old_revision" "$new_revision" "$old_ingress"; then
    fail_routed_region "$index" \
      "<promotion-history>" "could not durably record promoted region"
  fi
  PROMOTED_INDEXES+=("$index")
  if ! clear_promotion_marker; then
    fail_routed_region "$index" \
      "<promotion-marker>" "could not clear promotion marker"
  fi
  if ! cleanup_public_probe_tag; then
    fail_routed_region "$index" "<probe-tag-cleanup>" "failed to remove revision probe tag"
  fi
  smoke_through_load_balancer "$index"
  log "promoted ${PUBLIC_SERVICE}/${target} to ${new_revision}; load-balancer smoke passed; promoted regions: ${PROMOTED_REGIONS[*]}"
done

clear_promotion_history

log "${PUBLIC_SERVICE} routed deploy complete; ingress stayed ${PUBLIC_INGRESS} and no load-balancer route was changed"
