#!/usr/bin/env bash
# Refresh code on existing pre-split synthetic jobs without changing their
# identity, network, or secret bindings, except converting an existing plain
# TR_OPERATOR_IDENTITIES entry into its Secret Manager reference. The only
# schedule it sets is the media job's.
# The full synthetic.sh path remains reserved for the isolated observer/billing
# service deployment.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=scripts/deploy/_lib.sh
source "${SCRIPT_DIR}/_lib.sh"
# shellcheck source=scripts/deploy/_retired_soak.sh
source "${SCRIPT_DIR}/_retired_soak.sh"

[ -n "${IMAGE:-}" ] || {
  echo "ERROR: IMAGE is required" >&2
  exit 2
}

release="${TR_SYNTHETIC_RELEASE:-${SHA:-}}"
if [ -z "$release" ]; then
  release="$(git rev-parse --short HEAD 2>/dev/null || true)"
fi
[ -n "$release" ] || {
  echo "ERROR: SHA or TR_SYNTHETIC_RELEASE is required" >&2
  exit 2
}
release="${release:0:7}"

if [ -n "${TR_BILLING_SERVICE:-}" ]; then
  echo "ERROR: split service is configured; use synthetic.sh" >&2
  exit 2
fi
if [ "${TR_ALLOW_DEPLOYED_COMBINED_SURFACE:-}" = "true" ]; then
  echo "ERROR: image refresh must not enable the combined-surface bridge" >&2
  exit 2
fi

gc artifacts docker images describe "$IMAGE" >/dev/null

jobs=(
  "us-central1:trusted-router-synthetic-us-central1:health"
  "europe-west4:trusted-router-synthetic-europe-west4:health"
  "us-central1:trusted-router-throughput-us-central1:worker"
  "us-central1:trusted-router-image-generation-us-central1:worker"
  "us-central1:trusted-router-video-generation-us-central1:worker"
)

migrated_operator_identities=0

for entry in "${jobs[@]}"; do
  IFS=: read -r job_region job_name job_kind <<<"$entry"
  describe_status=0
  before="$(gc run jobs describe "$job_name" --region "$job_region" --format=json 2>/dev/null)" || describe_status=$?
  if [ "$describe_status" -ne 0 ]; then
    echo "ERROR: existing synthetic job ${job_name} is required (exit ${describe_status})" >&2
    exit 1
  fi

  surface="$(jq -r '
    [.spec.template.spec.template.spec.containers[0].env[]?
      | select(.name == "TR_SERVICE_SURFACE") | .value][0] // ""
  ' <<<"$before")"
  observer_secret_count="$(jq -r '
    [.spec.template.spec.template.spec.containers[0].env[]?
      | select(.name == "TR_OBSERVER_INTERNAL_TOKEN")]
    | length
  ' <<<"$before")"
  if [ "$surface" != "combined" ] || [ "$observer_secret_count" != "0" ]; then
    echo "ERROR: ${job_name} is not an approved pre-split combined job" >&2
    exit 1
  fi

  sensitive_before="$(jq -cS '{
    serviceAccountName: (.spec.template.spec.template.spec.serviceAccountName // null),
    vpcAccess: (.spec.template.spec.template.spec.vpcAccess // null),
    annotations: ((.spec.template.metadata.annotations // {})
      | del(."run.googleapis.com/client-name", ."run.googleapis.com/client-version")),
    secrets: ([.spec.template.spec.template.spec.containers[0].env[]?
      | select(.valueFrom != null)
      | {name, valueFrom}] | sort_by(.name))
  }' <<<"$before")"

  # Image-only refreshes still reconcile non-secret routing configuration.
  # Otherwise retired gateways survive indefinitely in an old job env var.
  # Bigtable analytics are retired: every job runs spanner-clickhouse and
  # carries none of the retired generation-table or read-mode settings.
  env_updates="^|^TR_RELEASE=${release}|TR_REGIONS=${TR_REGIONS}|TR_STORAGE_BACKEND=spanner-clickhouse"
  env_removals="TR_BIGTABLE_INSTANCE_ID,TR_BIGTABLE_GENERATION_TABLE,TR_BIGTABLE_APP_PROFILE_ID,TR_ANALYTICS_READ_MODE,TR_BIGTABLE_MIRROR_WRITES_ENABLED"
  if [ "$job_kind" = "health" ]; then
    env_updates="${env_updates}|TR_SYNTHETIC_CONTROL_PLANE_HEALTH_URL=https://trustedrouter.com"
    env_updates="${env_updates}|TR_SYNTHETIC_MINUTE_ROTATION=true"
  elif [ "$job_name" = "trusted-router-throughput-us-central1" ]; then
    env_updates="${env_updates}|TR_SYNTHETIC_THROUGHPUT_ROUTE_LIMIT=800|TR_SYNTHETIC_THROUGHPUT_ROUTES_PER_RUN=2|TR_SYNTHETIC_THROUGHPUT_HOT_PER_RUN=0"
    env_updates="${env_updates}|TR_SYNTHETIC_THROUGHPUT_MAX_TOKENS=2000"
    env_removals="${env_removals},TR_SYNTHETIC_THROUGHPUT_MINIMUM_OUTPUT_TOKENS"
  fi

  # A slow image model tried twice, then another provider's tried twice, takes
  # longer than the old five minutes.
  limit_args=()
  if [ "$job_name" = "trusted-router-image-generation-us-central1" ]; then
    limit_args=(--task-timeout 900s)
  fi

  plain_operator_identities="$(jq -r '
    [.spec.template.spec.template.spec.containers[0].env[]?
      | select(.name == "TR_OPERATOR_IDENTITIES" and .valueFrom == null)]
    | length
  ' <<<"$before")"
  expected_sensitive_after="$sensitive_before"
  secret_update_args=()
  if [ "$plain_operator_identities" != "0" ]; then
    env_removals="${env_removals},TR_OPERATOR_IDENTITIES"
    secret_update_args=(
      --update-secrets
      "TR_OPERATOR_IDENTITIES=trustedrouter-operator-identities:latest"
    )
    expected_sensitive_after="$(jq -cS '
      .secrets = (
        (.secrets + [{
          name: "TR_OPERATOR_IDENTITIES",
          valueFrom: {
            secretKeyRef: {
              name: "trustedrouter-operator-identities",
              key: "latest"
            }
          }
        }]) | sort_by(.name)
      )
    ' <<<"$sensitive_before")"
    migrated_operator_identities=1
  fi

  log "refreshing existing synthetic job ${job_name} in ${job_region}"
  redact_addresses --stderr gc run jobs update "$job_name" \
    --region "$job_region" \
    --image "$IMAGE" \
    --update-env-vars "$env_updates" \
    --remove-env-vars "$env_removals" \
    ${secret_update_args[@]+"${secret_update_args[@]}"} \
    ${limit_args[@]+"${limit_args[@]}"} \
    --quiet >/dev/null

  describe_status=0
  after="$(gc run jobs describe "$job_name" --region "$job_region" --format=json 2>/dev/null)" || describe_status=$?
  if [ "$describe_status" -ne 0 ]; then
    echo "ERROR: cannot read refreshed synthetic job ${job_name} in ${job_region} (exit ${describe_status})" >&2
    exit 1
  fi
  after_plain_operator_identities="$(jq -r '
    [.spec.template.spec.template.spec.containers[0].env[]?
      | select(.name == "TR_OPERATOR_IDENTITIES" and .valueFrom == null)]
    | length
  ' <<<"$after")"
  if [ "$after_plain_operator_identities" != "0" ]; then
    echo "ERROR: ${job_name} still carries plain TR_OPERATOR_IDENTITIES" >&2
    exit 1
  fi
  sensitive_after="$(jq -cS '{
    serviceAccountName: (.spec.template.spec.template.spec.serviceAccountName // null),
    vpcAccess: (.spec.template.spec.template.spec.vpcAccess // null),
    annotations: ((.spec.template.metadata.annotations // {})
      | del(."run.googleapis.com/client-name", ."run.googleapis.com/client-version")),
    secrets: ([.spec.template.spec.template.spec.containers[0].env[]?
      | select(.valueFrom != null)
      | {name, valueFrom}] | sort_by(.name))
  }' <<<"$after")"
  if [ "$sensitive_after" != "$expected_sensitive_after" ]; then
    echo "ERROR: ${job_name} identity, network, or secret bindings changed" >&2
    exit 1
  fi
done

# The one schedule this path sets: the media job's hours belong to its code.
media_scheduler="trusted-router-image-generation-us-central1-every-six-hours"
if ! gc scheduler jobs update http "$media_scheduler" \
  --location us-central1 \
  --schedule "$MEDIA_CHECK_SCHEDULE" \
  --quiet >/dev/null; then
  echo "::warning::${media_scheduler} keeps its old hours: most speech and transcription models go unchecked until a release sets them"
fi

# The deploy takes this path for every release until the split billing
# service exists, so the retired soak schedule and job are removed here too;
# they are pilot residue, not a refreshed job.
remove_retired_spend_lease_soak

if [ "$migrated_operator_identities" -eq 1 ]; then
  log "synthetic image refresh complete; identities, networks, and other secrets unchanged (migrated TR_OPERATOR_IDENTITIES to secret reference)"
else
  log "synthetic image refresh complete; identities, networks, and secrets unchanged"
fi
