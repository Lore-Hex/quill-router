#!/usr/bin/env bash
# Restore Cloud Run's desired traffic spec to the sole revision that is
# actually serving before creating another no-traffic revision. A failed
# update-traffic operation can leave spec.traffic at 90/10 while status.traffic
# correctly keeps 100% on the old revision; Cloud Run then refuses later
# deploys until the stale desired split is repaired.

set -euo pipefail

REGION="${1:?usage: $0 <region>}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=scripts/deploy/_deploy_hold.sh
source "${SCRIPT_DIR}/_deploy_hold.sh"
# shellcheck source=scripts/deploy/_lib.sh
source "${SCRIPT_DIR}/_lib.sh"

if deploy_region_is_held "$REGION"; then
  deploy_warn_region_held "$REGION"
  exit 0
fi

read_status=0
service_json="$(
  gc run services describe "$SERVICE" \
    --region="$REGION" \
    --format=json 2>/dev/null
)" || read_status=$?
if [ "$read_status" -ne 0 ]; then
  echo "ERROR: cannot read service ${SERVICE} in ${REGION} (exit ${read_status})" >&2
  exit 1
fi
active_revision="$(
  python3 "${SCRIPT_DIR}/resolve_active_revision.py" <<<"$service_json"
)"

log "normalizing ${SERVICE}/${REGION} desired traffic to active revision ${active_revision}"
redact_addresses -- gc run services update-traffic "$SERVICE" \
  --region="$REGION" \
  --to-revisions="${active_revision}=100" \
  --quiet
