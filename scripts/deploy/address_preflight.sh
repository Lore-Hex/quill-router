#!/usr/bin/env bash
# Read-only preflight for the deploy addresses (TR_OPERATOR_IDENTITIES,
# TR_RETIREMENT_NOTICES_PREVIEW_EMAIL, TR_PARTNER_INQUIRY_EMAIL).
#
# The addresses carry forward from the revision serving primary traffic unless
# exported (sticky_address_env in _active_revision.sh). In the release workflow
# this runs inside admit-cloud before the production deployment mutex is
# acquired, so a release that cannot resolve one stops with nothing reserved;
# rollout.sh checks again under the mutex. In the by-hand orchestrator
# (scripts/deploy-gcp.sh) it runs before infrastructure. It prints variable
# names only, never a value.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=scripts/deploy/_lib.sh
source "${SCRIPT_DIR}/_lib.sh"

export CLOUDSDK_CORE_LOG_HTTP=false
deploy_address_preflight
log "Address preflight: every deploy address resolves"
