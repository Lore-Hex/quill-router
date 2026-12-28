#!/usr/bin/env bash
# Read-only preflight for Pool (token auction) deployment settings.
#
# In the release workflow this runs inside admit-cloud before the production
# deployment mutex is acquired: if a release fails later in deploy,
# finalize-cloud retains that lease for an operator to recover. In the by-hand
# orchestrator (scripts/deploy-gcp.sh) it runs before infrastructure, schema
# migrations, image build, and secrets so a bad setting stops with nothing
# changed.
#
# Opt-in via TR_POOL_DEPLOY (0/unset=off, dark, 1=live). When off, unknown, or
# missing a valid allow-list in live mode, this script exits before sourcing
# _lib.sh so default releases and configuration refusals make no cloud call.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=scripts/deploy/pool_settings.sh
source "${SCRIPT_DIR}/pool_settings.sh"

if ! POOL_DEPLOY_MODE="$(pool_deploy_mode)"; then
  exit 1
fi
if [ "$POOL_DEPLOY_MODE" = "off" ]; then
  echo "Pool preflight: TR_POOL_DEPLOY is unset or 0; nothing to check." >&2
  exit 0
fi

pool_disable_gcloud_http_logging

# Check both lists before sourcing _lib.sh so a malformed one, or a missing
# TR_AUCTION_ALLOWED_WORKSPACES in live mode, is refused without any cloud call.
if ! pool_resolve_allow_list "$POOL_DEPLOY_MODE"; then
  exit 1
fi
if ! pool_resolve_selling_list; then
  exit 1
fi

# Source the shared deploy library only once the variable and allow-list are
# valid; _lib.sh resolves PROJECT_NUMBER via gcloud when sourced.
# shellcheck source=scripts/deploy/_lib.sh
source "${SCRIPT_DIR}/_lib.sh"

if ! pool_resolve_database; then
  exit 1
fi

if [ "$POOL_DEPLOY_MODE" = "dark" ]; then
  log "Pool preflight: dark (Pool closed)"
elif [ -n "$POOL_ALLOWED_WORKSPACES" ]; then
  log "Pool preflight: live for ${POOL_ALLOWED_SUMMARY}"
else
  log "Pool preflight: live for EVERY workspace"
fi
