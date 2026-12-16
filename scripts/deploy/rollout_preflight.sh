#!/usr/bin/env bash
# Read-only preflight before taking the production deployment mutex.
#
# In the production workflow (.github/workflows/deploy-production.yml) this
# runs in admit-cloud before Acquire production deployment mutex. rollout.sh
# also sources this file and calls run_rollout_preflight before its own
# direct-invocation acquisition, reusing OPTIONAL_SECRET_NAMES so the secret
# inventory is listed once.
#
# Checks:
#   1. Each of the three deploy-address secrets exists in the inventory and has
#      an ENABLED latest version (version metadata only, never a payload).
#   2. The primary serving revision read that rollout.sh runs under the lock
#      (active_revision_json) succeeds; any non-zero status, including the
#      fresh-environment status 3, refuses because the service must already
#      exist.
#
# Kept free of top-level set statements and cloud calls when sourced.

rollout_check_address_secrets() {
  local inventory="$1"
  local secret_id version_state status
  for secret_id in \
    trustedrouter-operator-identities \
    trustedrouter-retirement-notices-preview-email \
    trustedrouter-partner-inquiry-email; do
    if ! grep -Fxq -- "$secret_id" <<<"$inventory"; then
      echo "refusing rollout: missing required secret ${secret_id}" >&2
      return 1
    fi
    status=0
    version_state="$(
      gc secrets versions describe latest \
        --secret="$secret_id" \
        --format='value(state)' 2>/dev/null
    )" || status=$?
    if [ "$status" -ne 0 ]; then
      echo "refusing rollout: cannot read latest version metadata for secret ${secret_id} (exit ${status})" >&2
      return 1
    fi
    if [ "$version_state" != "ENABLED" ]; then
      case "$version_state" in
        DISABLED|DESTROYED)
          echo "refusing rollout: secret ${secret_id} lacks an ENABLED latest version (state=${version_state})" >&2
          ;;
        *)
          echo "refusing rollout: secret ${secret_id} lacks an ENABLED latest version" >&2
          ;;
      esac
      return 1
    fi
  done
}

rollout_check_primary_revision() {
  local status=0
  active_revision_json "$TR_PRIMARY_REGION" true >/dev/null || status=$?
  if [ "$status" -eq 0 ]; then
    return 0
  fi
  if [ "$status" -eq 3 ]; then
    echo "refusing rollout: primary service ${SERVICE} in ${TR_PRIMARY_REGION} was not found; the service must already exist" >&2
  else
    echo "refusing rollout: primary service ${SERVICE} in ${TR_PRIMARY_REGION} failed active-revision check; the service must already exist" >&2
  fi
  return 1
}

run_rollout_preflight() {
  local inventory="${1-}"
  local have_inventory="${2:-0}"
  if [ "$have_inventory" != "1" ]; then
    if ! inventory="$(gc secrets list --format='value(name)' 2>/dev/null)"; then
      log "cannot list optional secret inventory"
      return 1
    fi
  fi
  rollout_check_address_secrets "$inventory" || return 1
  rollout_check_primary_revision || return $?
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
  set -euo pipefail
  SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
  # shellcheck source=scripts/deploy/_lib.sh
  source "${SCRIPT_DIR}/_lib.sh"
  export CLOUDSDK_CORE_LOG_HTTP=false
  run_rollout_preflight
  log "Rollout preflight: required secrets have ENABLED latest versions and primary revision is readable"
fi
