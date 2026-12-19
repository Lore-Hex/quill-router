#!/usr/bin/env bash
# Ramp the three secondary Cloud Run regions serially. The serving revision
# is resolved immediately before each ramp; the workflow's job-start snapshot
# is diagnostic context only.

set -euo pipefail
export CLOUDSDK_CORE_LOG_HTTP=false

PROJECT_ID="${PROJECT_ID:-quill-cloud-proxy}"
SERVICE="${SERVICE:-trusted-router}"
RUNNER_TEMP="${RUNNER_TEMP:-${TMPDIR:-/tmp}}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=scripts/deploy/_deploy_hold.sh
source "${SCRIPT_DIR}/_deploy_hold.sh"
# shellcheck source=scripts/deploy/deploy_mutex.sh
source "${SCRIPT_DIR}/deploy_mutex.sh"
# shellcheck source=scripts/deploy/_revision_ordinal.sh
source "${SCRIPT_DIR}/_revision_ordinal.sh"
if ! declare -F redact_addresses >/dev/null 2>&1; then
  TR_LIB_HELPERS_ONLY=1
  # shellcheck source=scripts/deploy/_lib.sh
  source "${SCRIPT_DIR}/_lib.sh"
  unset TR_LIB_HELPERS_ONLY
fi

watchdog_extra=()
if [ -n "${WD_EXTRA:-}" ]; then
  read -r -a watchdog_extra <<<"${WD_EXTRA}"
fi

previous_revision() {
  case "$1" in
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
  service_json="$(gcloud run services describe "${SERVICE}" \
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
  redact_addresses -- gcloud run services update-traffic "${SERVICE}" \
    --region="${region}" --project="${PROJECT_ID}" \
    --to-revisions="${target}=100" --quiet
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
  local watchdog_args

  REGION_OUTCOME=""
  revision="$(new_revision "$region")"
  snapshot="$(previous_revision "$region")"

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
  watchdog_baseline="${RUNNER_TEMP}/final-watchdog-baseline-${region}.json"
  if [ "$RAMP_BASELINE" = "$revision" ]; then
    echo "${region} already serves ${revision} at 100%; skipping traffic stages"
  elif ! TR_STAGED_WATCHDOG_BASELINE_FILE="${watchdog_baseline}" \
      TR_SECONDARY_STARTED_AT="${rollout_started_at}" \
      bash "${SCRIPT_DIR}/staged_traffic.sh" \
        "${region}" "${revision}" "${RAMP_BASELINE}"; then
    rollback_region "${region}" || true
    return 1
  fi

  if ! resolve_current_revision "$region" || [ "$CURRENT_REVISION" != "$revision" ]; then
    echo "${region} staged rollout did not put 100% on ${revision}"
    rollback_region "${region}" || true
    return 1
  fi

  # 1 minute, not 3 (Joseph, 2026-08-25): by the time a secondary
  # reaches 100%, the image has served the primary's full ramp AND
  # its 3-minute canary, plus this region's own two gated windows.
  watchdog_args=(
    --regions "${region}"
    --duration-min 1
    --rollback-after 2
    --slo-class router_core
  )
  if [ -s "$watchdog_baseline" ]; then
    watchdog_args+=(--baseline-input "$watchdog_baseline")
  fi
  if [ "${#watchdog_extra[@]}" -gt 0 ]; then
    if ! python3 "${SCRIPT_DIR}/watchdog.py" \
        "${watchdog_args[@]}" "${watchdog_extra[@]}"; then
      rollback_region "${region}"
      return 1
    fi
  elif ! python3 "${SCRIPT_DIR}/watchdog.py" "${watchdog_args[@]}"; then
    rollback_region "${region}"
    return 1
  fi

  if ! bash "${SCRIPT_DIR}/assert_no_billing_5xx.sh" \
      "${region}" "${rollout_started_at}" "${revision}"; then
    rollback_region "${region}"
    return 1
  fi
  REGION_OUTCOME="ramped"
}

# Incident containment from #695 (billing 5xx, 2026-08-20): every secondary
# no-traffic warm was joined successfully by the deploy job before this script
# was started. Run without --region, the three secondary 10/50/100 ramps here
# are explicit, serial and stop-on-failure. The workflow instead runs one
# worker per region (coordinate_secondaries.py): together by default, serial
# with TR_DEPLOY_SECONDARIES_SERIAL=1. A worker refuses its next shift and
# rolls back once a sibling has failed (staged_traffic.sh shift_traffic).

held=""
ramped=""
refused=""
ramp_status=0
regions=(europe-west4 us-east4 southamerica-east1)
if [ "$#" -ne 0 ]; then
  if [ "$#" -ne 2 ] || [ "$1" != "--region" ]; then
    echo "usage: $0 [--region SECONDARY]" >&2; exit 2
  fi
  case "$2" in
    europe-west4|us-east4|southamerica-east1) regions=("$2") ;;
    *) echo "not a secondary region: $2" >&2; exit 2 ;;
  esac
fi
for region in "${regions[@]}"; do
  if ! ramp_secondary "$region"; then
    if [ -n "${TR_SECONDARY_READY_FILE:-}" ]; then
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
