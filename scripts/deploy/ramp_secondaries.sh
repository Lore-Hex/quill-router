#!/usr/bin/env bash
# Ramp the three secondary Cloud Run regions serially, or the one region named
# with --region, which is how coordinate_secondaries.py runs all four. The
# serving revision is resolved immediately before each ramp; the workflow's
# job-start snapshot is diagnostic context only.

set -euo pipefail
export CLOUDSDK_CORE_LOG_HTTP=false

PROJECT_ID="${PROJECT_ID:-quill-cloud-proxy}"
SERVICE="${SERVICE:-trusted-router}"
RUNNER_TEMP="${RUNNER_TEMP:-${TMPDIR:-/tmp}}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=scripts/deploy/_bounded_gcloud.sh
source "${SCRIPT_DIR}/_bounded_gcloud.sh"
# shellcheck source=scripts/deploy/_deploy_hold.sh
source "${SCRIPT_DIR}/_deploy_hold.sh"
# shellcheck source=scripts/deploy/deploy_mutex.sh
source "${SCRIPT_DIR}/deploy_mutex.sh"
# shellcheck source=scripts/deploy/_revision_ordinal.sh
source "${SCRIPT_DIR}/_revision_ordinal.sh"
# shellcheck source=scripts/deploy/_primary_result.sh
source "${SCRIPT_DIR}/_primary_result.sh"
if ! declare -F redact_addresses >/dev/null 2>&1; then
  TR_LIB_HELPERS_ONLY=1
  # shellcheck source=scripts/deploy/_lib.sh
  source "${SCRIPT_DIR}/_lib.sh"
  unset TR_LIB_HELPERS_ONLY
fi
# shellcheck source=scripts/deploy/_cloud_run_revision_probe.sh
source "${SCRIPT_DIR}/_cloud_run_revision_probe.sh"

watchdog_extra=()
if [ -n "${WD_EXTRA:-}" ]; then
  read -r -a watchdog_extra <<<"${WD_EXTRA}"
fi

previous_revision() {
  case "$1" in
    us-central1) printf '%s\n' "${PREV_US_CENTRAL1:?PREV_US_CENTRAL1 is required}" ;;
    europe-west4) printf '%s\n' "${PREV_EU:?PREV_EU is required}" ;;
    us-east4) printf '%s\n' "${PREV_US_EAST4:?PREV_US_EAST4 is required}" ;;
    southamerica-east1)
      printf '%s\n' "${PREV_SOUTHAMERICA_EAST1:?PREV_SOUTHAMERICA_EAST1 is required}"
      ;;
    *) return 1 ;;
  esac
}

new_revision() {
  case "$1" in
    us-central1) printf '%s\n' "${NEW_US_CENTRAL1:?NEW_US_CENTRAL1 is required}" ;;
    europe-west4) printf '%s\n' "${NEW_EU:?NEW_EU is required}" ;;
    us-east4) printf '%s\n' "${NEW_US_EAST4:?NEW_US_EAST4 is required}" ;;
    southamerica-east1)
      printf '%s\n' "${NEW_SOUTHAMERICA_EAST1:?NEW_SOUTHAMERICA_EAST1 is required}"
      ;;
    *) return 1 ;;
  esac
}

traffic_split() {
  python3 -c '
import json, sys
service = json.load(sys.stdin)
parts = []
for item in service.get("status", {}).get("traffic", []):
    if int(item.get("percent") or 0) > 0:
        parts.append("%s:%s" % (item.get("revisionName", "<missing>"), item.get("percent")))
print(",".join(parts) or "<none>")
'
}

resolve_current_revision() {
  local region="$1"
  local service_json status=0
  service_json="$("${GCLOUD_READ[@]}" run services describe "${SERVICE}" \
      --region="${region}" --project="${PROJECT_ID}" --format=json 2>/dev/null)" || status=$?
  if [ "$status" -ne 0 ]; then
    echo "::error::${region} traffic lookup failed (exit ${status})" >&2
    return 1
  fi
  if ! CURRENT_REVISION="$(python3 "${SCRIPT_DIR}/resolve_active_revision.py" \
      <<<"${service_json}")"; then
    echo "::error::${region} has no unambiguous 100%-traffic serving revision; split=$(traffic_split <<<"${service_json}")" >&2
    return 1
  fi
}

append_region() {
  local variable="$1"
  local region="$2"
  local value="${!variable}"
  if [ -n "$value" ]; then
    printf -v "$variable" '%s,%s' "$value" "$region"
  else
    printf -v "$variable" '%s' "$region"
  fi
}

RAMP_BASELINE=""
RAMP_NEW_REVISION=""

rollback_region() {
  local region="$1"
  local target="$RAMP_BASELINE"
  local target_ordinal
  local baseline_ordinal

  if deploy_region_is_held "$region"; then
    deploy_warn_region_held "$region"
    return 0
  fi
  if [ -z "$target" ]; then
    echo "no prior ${region} revision recorded; cannot rollback"
    return 1
  fi
  if [ "$target" = "$RAMP_NEW_REVISION" ]; then
    echo "${region} served ${target} before this rollout, which has moved nothing there; traffic untouched"
    return 0
  fi
  # Rolling back to the ramp-time baseline itself needs no ordering, and must
  # not depend on a fresh lookup succeeding (an operator-named baseline is
  # ordered by a gcloud call).
  if [ "$target" != "$RAMP_BASELINE" ] && {
     ! target_ordinal="$(revision_ordinal "$target" "$region")" ||
     ! baseline_ordinal="$(revision_ordinal "$RAMP_BASELINE" "$region")"; }; then
    echo "::error::${region} rollback refused because revision order is unknown" >&2
    return 1
  fi
  if [ "$target" != "$RAMP_BASELINE" ] && [ "$target_ordinal" -lt "$baseline_ordinal" ]; then
    echo "::error::${region} rollback refused: ${target} is older than ramp-time serving revision ${RAMP_BASELINE}" >&2
    return 1
  fi

  # A third revision appearing during this ramp is another operator action.
  # A split is expected while staged_traffic.sh is unwinding, so only a sole
  # serving revision can prove intervention here.
  local rollback_current=""
  if resolve_current_revision "$region"; then
    rollback_current="$CURRENT_REVISION"
    if [ "$rollback_current" != "$RAMP_BASELINE" ] &&
       [ "$rollback_current" != "$RAMP_NEW_REVISION" ]; then
      echo "::warning::${region} operator intervention during rollback: snapshot=$(previous_revision "$region") current=${rollback_current} new=${RAMP_NEW_REVISION}; traffic untouched"
      return 0
    fi
  fi

  echo "${region} canary failed; rolling traffic back to ${target}"
  deploy_mutex_assert || return 1
  redact_addresses -- "${GCLOUD_CHANGE[@]}" run services update-traffic "${SERVICE}" \
    --region="${region}" --project="${PROJECT_ID}" \
    --to-revisions="${target}=100" --quiet
}

# A warmed revision that gets no ramp still has the tag its warm gave it, and
# with that its paid minimum of instances. A ramp removes the tag itself, and
# the workflow does after a failure.
release_probe_tag() {
  local region="$1" revision="$2" tagged
  if tagged="$(cloud_run_probe_tag_revision "$SERVICE" "$region" "$PROJECT_ID" staged-probe)"; then
    [ "$tagged" = "$revision" ] || return 0
    if deploy_mutex_assert &&
       cloud_run_probe_tag_remove "$SERVICE" "$region" "$PROJECT_ID" staged-probe; then
      return 0
    fi
  fi
  echo "::warning::${region}: ${revision} may still have its staged-probe tag"
}

# The last canary and billing gate of a region.
final_gates() {
  local region="$1" started_at="$2" revision="$3" baseline="$4"
  local canary_minutes=1
  local watchdog_args
  # 1 minute, not 3 (Joseph, 2026-08-25): by the time a secondary
  # reaches 100%, the image has served the primary's full ramp AND
  # its 3-minute canary, plus this region's own two gated windows.
  # The primary has nothing before it, and keeps the 3 minutes.
  if [ "$region" = "us-central1" ]; then canary_minutes=3; fi
  watchdog_args=(
    --regions "${region}"
    --duration-min "$canary_minutes"
    --rollback-after 2
    --slo-class router_core
  )
  if [ -s "$baseline" ]; then
    watchdog_args+=(--baseline-input "$baseline")
  fi
  if [ "${#watchdog_extra[@]}" -gt 0 ]; then
    watchdog_args+=("${watchdog_extra[@]}")
  fi
  python3 "${SCRIPT_DIR}/watchdog.py" "${watchdog_args[@]}" || return 1
  bash "${SCRIPT_DIR}/assert_no_billing_5xx.sh" "${region}" "${started_at}" "${revision}"
}

REGION_OUTCOME=""
ramp_secondary() {
  local region="$1"
  local revision
  local snapshot
  local current_ordinal
  local new_ordinal
  local rollout_started_at
  local watchdog_baseline
  local staged=0

  REGION_OUTCOME=""
  # `if ! ramp_secondary` turns errexit off in here.
  revision="$(new_revision "$region")" || return 1
  snapshot="$(previous_revision "$region")" || return 1

  if deploy_region_is_held "$region"; then
    deploy_warn_region_held "$region"
    REGION_OUTCOME="held"
    return 0
  fi
  if ! resolve_current_revision "$region"; then
    REGION_OUTCOME="refused"
    return 0
  fi
  RAMP_BASELINE="$CURRENT_REVISION"
  RAMP_NEW_REVISION="$revision"
  echo "${region} ramp baseline: snapshot=${snapshot} current=${RAMP_BASELINE} new=${revision}"

  if [ "$RAMP_BASELINE" != "$snapshot" ] && [ "$RAMP_BASELINE" != "$revision" ]; then
    echo "::warning::${region} operator intervention: snapshot=${snapshot} current=${RAMP_BASELINE} new=${revision}; traffic untouched"
    release_probe_tag "$region" "$revision"
    REGION_OUTCOME="held"
    return 0
  fi
  # Only a ramp needs the order, so a hold above never depends on it.
  if ! current_ordinal="$(revision_ordinal "$RAMP_BASELINE" "$region")" ||
     ! new_ordinal="$(revision_ordinal "$revision" "$region")"; then
    echo "::error::${region} ramp refused because revision order is unknown" >&2
    REGION_OUTCOME="refused"
    return 0
  fi
  if [ "$new_ordinal" -lt "$current_ordinal" ]; then
    echo "::error::${region} ramp refused: new revision ${revision} is older than current serving revision ${RAMP_BASELINE}" >&2
    REGION_OUTCOME="refused"
    return 0
  fi

  rollout_started_at="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
  # The first region's billing gate looks at the time of the warm-up too.
  if [ "$region" = "us-central1" ]; then
    rollout_started_at="${TR_PRIMARY_STARTED_AT:-$rollout_started_at}"
  fi
  watchdog_baseline="${RUNNER_TEMP}/final-watchdog-baseline-${region}.json"
  if [ "$RAMP_BASELINE" = "$revision" ]; then
    # Somebody put it there before this rollout, which has moved nothing here:
    # it goes nowhere if us-central1 fails.
    echo "${region} already serves ${revision} at 100%; skipping traffic stages"
    release_probe_tag "$region" "$revision"
  else
    TR_STAGED_WATCHDOG_BASELINE_FILE="${watchdog_baseline}" \
      TR_SECONDARY_STARTED_AT="${rollout_started_at}" \
      bash "${SCRIPT_DIR}/staged_traffic.sh" \
        "${region}" "${revision}" "${RAMP_BASELINE}" || staged=$?
    if [ "$region" = "us-central1" ] && primary_passed; then
      # staged_traffic.sh ran the gates below and told the other regions, before
      # it gave the old revision up. Alone, this one does not go back any more.
      [ "$staged" -eq 0 ] || return 1
      REGION_OUTCOME="ramped"
      return 0
    fi
    if [ "$staged" -ne 0 ]; then
      # 3: it has gone back, or somebody has moved it since.
      [ "$staged" -eq 3 ] || rollback_region "${region}" || true
      return 1
    fi
  fi

  if ! resolve_current_revision "$region" || [ "$CURRENT_REVISION" != "$revision" ]; then
    echo "${region} staged rollout did not put 100% on ${revision}"
    say_primary failed "$region" || true
    rollback_region "${region}" || true
    return 1
  fi

  if ! final_gates "$region" "$rollout_started_at" "$revision" "$watchdog_baseline"; then
    say_primary failed "$region" || true
    rollback_region "${region}"
    return 1
  fi
  # Where somebody has moved us-central1 during its gates it has not passed, and
  # stays there. A look that fails says nothing.
  if [ "$region" = "us-central1" ] && resolve_current_revision "$region" 2>/dev/null &&
     [ "$CURRENT_REVISION" != "$revision" ]; then
    echo "${region} does not serve 100% on ${revision} any more"
    return 1
  fi
  REGION_OUTCOME="ramped"
}

# Incident containment from #695 (billing 5xx, 2026-08-20): every secondary
# no-traffic warm was joined successfully by the deploy job before this script
# was started. Run without --region, the three secondary 10/50/100 ramps here
# are explicit, serial and stop-on-failure. The workflow instead runs one
# worker per region (coordinate_secondaries.py): us-central1 first, then the
# others together by default, serial with TR_DEPLOY_SECONDARIES_SERIAL=1. A
# worker refuses its next shift and rolls back once a sibling has failed
# (staged_traffic.sh shift_traffic).

held=""
ramped=""
refused=""
ramp_status=0
regions=(europe-west4 us-east4 southamerica-east1)
if [ "$#" -ne 0 ]; then
  if [ "$#" -ne 2 ] || [ "$1" != "--region" ]; then
    echo "usage: $0 [--region REGION]" >&2; exit 2
  fi
  case "$2" in
    us-central1|europe-west4|us-east4|southamerica-east1) regions=("$2") ;;
    *) echo "not a control-plane region: $2" >&2; exit 2 ;;
  esac
fi
for region in "${regions[@]}"; do
  if ! ramp_secondary "$region"; then
    if [ "$region" = "us-central1" ] && primary_passed; then
      echo "::error::${region} passed its rollout and stays on the new revision, but what it had to clean up is not done (above). A region that is still ramping goes back; one that has handed off stays."
    elif [ "$region" = "us-central1" ]; then
      echo "::error::${region} failed; the coordinator admits no further region and has those it admitted roll back."
    elif [ -n "${TR_SECONDARY_READY_FILE:-}" ]; then
      echo "::error::${region} failed; the coordinator stops admissions and joins every in-flight retention monitor."
    elif [ "$region" = "southamerica-east1" ]; then
      echo "::error::${region} ramp failed and was rolled back."
    else
      echo "::error::${region} ramp failed and was rolled back. Later regions remain warm at zero traffic and never received traffic."
    fi
    ramp_status=1
    break
  fi
  case "$REGION_OUTCOME" in
    held) append_region held "$region" ;;
    ramped) append_region ramped "$region" ;;
    refused)
      append_region refused "$region"
      ramp_status=1
      break
      ;;
  esac
done

echo "held=${held} ramped=${ramped} refused=${refused}"

if [ "${ramp_status}" -ne 0 ]; then
  exit "${ramp_status}"
fi
