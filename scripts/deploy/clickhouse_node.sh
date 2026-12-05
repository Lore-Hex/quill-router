#!/usr/bin/env bash
# Provision the analytics ClickHouse node.
#
# The default 500 GB disk preserves comfortable headroom at the measured row
# density while immutable Parquet remains the long-term raw source of truth.
#
# NETWORKING: no public IP. Under the Bigtable-replay ingestion design only the
# ingester talks to ClickHouse, and the ingester runs on this same host, so
# nothing needs to reach it from outside the VPC. That is a security property
# worth keeping: do not add an external IP to "make testing easier" — use
# `gcloud compute ssh --tunnel-through-iap` instead.
#
# Idempotent: re-running skips resources that already exist.
set -euo pipefail

PROJECT="${PROJECT:-quill-cloud-proxy}"
ZONE="${ZONE:-us-central1-a}"          # colocated with Spanner to keep the ingest scan local
NAME="${NAME:-tr-clickhouse-1}"
MACHINE="${MACHINE:-e2-standard-4}"    # 4 vCPU / 16 GB
DISK_GB="${DISK_GB:-500}"
DISK_TYPE="${DISK_TYPE:-pd-ssd}"
SECRET="${SECRET:-trustedrouter-clickhouse-password}"
SERVICE_ACCOUNT="${SERVICE_ACCOUNT:-}"
SNAPSHOT_POLICY="${SNAPSHOT_POLICY:-tr-clickhouse-daily-snapshots}"

log() { printf '\n=== %s\n' "$*"; }

log "project=$PROJECT zone=$ZONE name=$NAME machine=$MACHINE disk=${DISK_GB}GB"

# ---------------------------------------------------------------- password
if gcloud secrets describe "$SECRET" --project "$PROJECT" >/dev/null 2>&1; then
  log "secret $SECRET already exists — reusing"
else
  log "creating secret $SECRET"
  # Generated here and never echoed; the VM reads it from Secret Manager at boot.
  python3 -c "import secrets;print(secrets.token_urlsafe(32),end='')" \
    | gcloud secrets create "$SECRET" --project "$PROJECT" --data-file=- --replication-policy=automatic
fi

# ---------------------------------------------------------------- firewall
# The ClickHouse firewall rules are owned by Terraform (quill-cloud-infra
# envs/gcp-prod, module clickhouse-cluster), which admits only the clients'
# subnets and refuses every other internal source. This script never creates
# or widens them; it refuses to continue if they are absent.
if gcloud compute firewall-rules describe tr-clickhouse-internal --project "$PROJECT" >/dev/null 2>&1 \
   && gcloud compute firewall-rules describe tr-clickhouse-node-to-node --project "$PROJECT" >/dev/null 2>&1 \
   && gcloud compute firewall-rules describe tr-clickhouse-deny-internal --project "$PROJECT" >/dev/null 2>&1; then
  log "firewall rules exist (Terraform-owned)"
else
  echo "ClickHouse firewall rules are missing: apply quill-cloud-infra envs/gcp-prod first" >&2
  exit 1
fi

# ------------------------------------------------------------------- egress
# The node has NO external IP, so without Cloud NAT it cannot reach
# deb.debian.org and the ClickHouse install fails with "Network is
# unreachable". NAT gives egress only — no inbound path is created, so the
# security posture is unchanged.
if gcloud compute routers describe tr-nat-router --region "${ZONE%-*}" --project "$PROJECT" >/dev/null 2>&1; then
  log "cloud router exists"
else
  log "creating cloud router"
  gcloud compute routers create tr-nat-router --network default \
    --region "${ZONE%-*}" --project "$PROJECT"
fi
if gcloud compute routers nats describe tr-nat --router tr-nat-router --region "${ZONE%-*}" --project "$PROJECT" >/dev/null 2>&1; then
  log "cloud NAT exists"
else
  log "creating cloud NAT (egress only)"
  gcloud compute routers nats create tr-nat --router tr-nat-router \
    --region "${ZONE%-*}" --project "$PROJECT" \
    --auto-allocate-nat-external-ips --nat-all-subnet-ip-ranges
fi

# ---------------------------------------------------------------- startup
# The startup script lives in its own file rather than a heredoc inside $( ):
# bash parses quotes inside command substitution, so a single apostrophe in a
# comment there silently breaks the whole script (it did).
STARTUP_FILE="$(dirname "$0")/clickhouse_startup.sh"
# The startup script installs these before it installs the server, so a new
# node never starts with the open built-in user, outbound table functions or
# the metadata server in reach. They are the files apply_node_config.sh rolls.
NODE_CONFIG="$(dirname "$0")/clickhouse-node-config"
LOCKDOWN_FILES="tr-default-user-xml=${NODE_CONFIG}/tr-default-user.xml"
LOCKDOWN_FILES+=",tr-egress-xml=${NODE_CONFIG}/tr-egress.xml"
LOCKDOWN_FILES+=",tr-metadata-block-sh=${NODE_CONFIG}/tr-clickhouse-metadata-block.sh"
LOCKDOWN_FILES+=",tr-metadata-block-conf=${NODE_CONFIG}/tr-metadata-block.conf"

if gcloud compute instances describe "$NAME" --zone "$ZONE" --project "$PROJECT" >/dev/null 2>&1; then
  log "instance $NAME already exists — skipping create"
else
  log "creating instance (no external IP)"
  service_account_args=()
  if [ -n "$SERVICE_ACCOUNT" ]; then
    service_account_args=(--service-account "$SERVICE_ACCOUNT")
  fi
  gcloud compute instances create "$NAME" \
    --project "$PROJECT" --zone "$ZONE" \
    --machine-type "$MACHINE" \
    --image-family debian-12 --image-project debian-cloud \
    --boot-disk-size "${DISK_GB}GB" --boot-disk-type "$DISK_TYPE" \
    --no-boot-disk-auto-delete \
    --deletion-protection \
    --tags tr-clickhouse \
    --no-address \
    "${service_account_args[@]}" \
    --scopes https://www.googleapis.com/auth/cloud-platform \
    --metadata-from-file "startup-script=${STARTUP_FILE},${LOCKDOWN_FILES}" \
    --metadata clickhouse-password-secret="$SECRET"
fi

# Keep the analytics volume if an existing VM is accidentally deleted. The
# explicit update also repairs nodes created before these flags were added.
gcloud compute instances set-disk-auto-delete "$NAME" \
  --project "$PROJECT" --zone "$ZONE" \
  --disk "$NAME" --no-auto-delete
gcloud compute instances update "$NAME" \
  --project "$PROJECT" --zone "$ZONE" \
  --deletion-protection

if gcloud compute resource-policies describe "$SNAPSHOT_POLICY" \
    --project "$PROJECT" --region "${ZONE%-*}" >/dev/null 2>&1; then
  attached_policies="$(gcloud compute disks describe "$NAME" \
    --project "$PROJECT" --zone "$ZONE" \
    --format='value(resourcePolicies.basename())')"
  if ! grep -Fxq "$SNAPSHOT_POLICY" <<<"$attached_policies"; then
    gcloud compute disks add-resource-policies "$NAME" \
      --project "$PROJECT" --zone "$ZONE" \
      --resource-policies="$SNAPSHOT_POLICY"
  fi
fi

log "done. tail provisioning with:"
echo "  gcloud compute ssh $NAME --zone $ZONE --project $PROJECT --tunnel-through-iap --command 'sudo tail -f /var/log/tr-clickhouse-startup.log'"
