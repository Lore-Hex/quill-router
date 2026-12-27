#!/usr/bin/env bash
# Deploy stage-1 outbox ingestion to the internal-only ClickHouse VM.
#
# All node access goes through `gcloud compute ssh --tunnel-through-iap`.
# This script does not add an external IP and does not enable the application
# enqueue setting.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"
# shellcheck source=scripts/deploy/_clickhouse_bundle.sh
source "${SCRIPT_DIR}/_clickhouse_bundle.sh"
# shellcheck source=scripts/deploy/_clickhouse_publisher.sh
source "${SCRIPT_DIR}/_clickhouse_publisher.sh"
PROJECT="${PROJECT:-quill-cloud-proxy}"
# The workers run on the publisher only (G1 in
# docs/design/clickhouse-high-availability.md): tr-clickhouse-1 until a takeover.
# Hold the role lock while choosing the node and installing, so a takeover
# cannot move the publisher underneath this run.
clickhouse_role_lock_take clickhouse_live_ingestion || exit 1
trap 'clickhouse_role_lock_release' EXIT
NAME="${NAME:-$(clickhouse_publisher)}"
ZONE="${ZONE:-$(clickhouse_zone_of "$NAME")}"
SECRET="${SECRET:-trustedrouter-clickhouse-password}"

ssh_node() {
  gcloud compute ssh "$NAME" \
    --project="$PROJECT" \
    --zone="$ZONE" \
    --tunnel-through-iap \
    --quiet \
    "$@"
}

external_ip=$(gcloud compute instances describe "$NAME" \
  --project="$PROJECT" \
  --zone="$ZONE" \
  --format='value(networkInterfaces[0].accessConfigs[0].natIP)')
if [ -n "$external_ip" ]; then
  echo "refusing deployment: $NAME has external IP $external_ip" >&2
  exit 1
fi
require_clickhouse_publisher "$NAME"

# The operational drain restarted below writes its heartbeat to this table;
# create it first, so a node deploy that runs before the production schema
# migration does not leave the drain failing that write every pass.
GCP_PROJECT_ID="$PROJECT" \
SPANNER_INSTANCE_ID="${SPANNER_INSTANCE_ID:-trusted-router-nam6}" \
SPANNER_DATABASE_ID="${SPANNER_DATABASE_ID:-trusted-router}" \
  "${SCRIPT_DIR}/migrate_operational_outbox_heartbeat.sh"
# The delivery check in this bundle reads an index that this makes, and waits for.
GCP_PROJECT_ID="$PROJECT" \
SPANNER_INSTANCE_ID="${SPANNER_INSTANCE_ID:-trusted-router-nam6}" \
SPANNER_DATABASE_ID="${SPANNER_DATABASE_ID:-trusted-router}" \
  "${SCRIPT_DIR}/migrate_generation_records.sh" --apply
# The workspace directory refresh reads the role's view; create it first too.
GCP_PROJECT_ID="$PROJECT" \
SPANNER_INSTANCE_ID="${SPANNER_INSTANCE_ID:-trusted-router-nam6}" \
SPANNER_DATABASE_ID="${SPANNER_DATABASE_ID:-trusted-router}" \
  "${SCRIPT_DIR}/migrate_clickhouse_node_role.sh"

archive=$(mktemp "${TMPDIR:-/tmp}/tr-clickhouse-live.XXXXXX.tar.gz")
trap 'clickhouse_role_lock_release; rm -f "$archive"' EXIT
build_clickhouse_bundle "$ROOT" "$archive"

ssh_node --command="sudo mkdir -p /opt/tr-clickhouse"
ssh_node --command="sudo tar -xzf - -C /opt/tr-clickhouse" < "$archive"

password=$(gcloud secrets versions access latest \
  --secret="$SECRET" \
  --project="$PROJECT")
printf 'CH_PASSWORD=%s\n' "$password" |
  ssh_node --command="sudo sh -c 'umask 077; cat > /etc/tr-clickhouse-ingest.env'"
unset password

ssh_node --command="sudo sh -c '
  set -eu
  if ! id tr-clickhouse-ingest >/dev/null 2>&1; then
    useradd --system --home /var/lib/tr-clickhouse-ingest --create-home \
      --shell /usr/sbin/nologin tr-clickhouse-ingest
  fi
  apt-get update -y
  apt-get install -y python3-venv
  python3 -m venv /opt/tr-clickhouse/venv
  /opt/tr-clickhouse/venv/bin/pip install --disable-pip-version-check \
    -r /opt/tr-clickhouse/clickhouse/requirements-live.txt
  install -m 0644 /opt/tr-clickhouse/clickhouse/tr-clickhouse-ingest.service \
    /etc/systemd/system/tr-clickhouse-ingest.service
  install -m 0644 /opt/tr-clickhouse/clickhouse/tr-clickhouse-workspace-directory.service \
    /etc/systemd/system/tr-clickhouse-workspace-directory.service
  install -m 0644 /opt/tr-clickhouse/clickhouse/tr-clickhouse-workspace-directory.timer \
    /etc/systemd/system/tr-clickhouse-workspace-directory.timer
  install -m 0644 /opt/tr-clickhouse/clickhouse/tr-clickhouse-overrun-rollup.service \
    /etc/systemd/system/tr-clickhouse-overrun-rollup.service
  install -m 0644 /opt/tr-clickhouse/clickhouse/tr-clickhouse-overrun-rollup.timer \
    /etc/systemd/system/tr-clickhouse-overrun-rollup.timer
  install -m 0644 /opt/tr-clickhouse/clickhouse/tr-clickhouse-archive.service \
    /etc/systemd/system/tr-clickhouse-archive.service
  install -m 0644 /opt/tr-clickhouse/clickhouse/tr-clickhouse-archive.timer \
    /etc/systemd/system/tr-clickhouse-archive.timer
  install -m 0644 /opt/tr-clickhouse/clickhouse/tr-clickhouse-archive-restore.service \
    /etc/systemd/system/tr-clickhouse-archive-restore.service
  install -m 0644 /opt/tr-clickhouse/clickhouse/tr-clickhouse-archive-restore.timer \
    /etc/systemd/system/tr-clickhouse-archive-restore.timer
  install -m 0644 /opt/tr-clickhouse/clickhouse/tr-clickhouse-rollup-hourly.service \
    /etc/systemd/system/tr-clickhouse-rollup-hourly.service
  install -m 0644 /opt/tr-clickhouse/clickhouse/tr-clickhouse-rollup-hourly.timer \
    /etc/systemd/system/tr-clickhouse-rollup-hourly.timer
  install -m 0644 /opt/tr-clickhouse/clickhouse/tr-clickhouse-rollup-daily.service \
    /etc/systemd/system/tr-clickhouse-rollup-daily.service
  install -m 0644 /opt/tr-clickhouse/clickhouse/tr-clickhouse-rollup-daily.timer \
    /etc/systemd/system/tr-clickhouse-rollup-daily.timer
  # The operational drain and the delivery verifier are installed by
  # clickhouse_operational_analytics.sh, but their unit files ship in this
  # bundle too and carry the Spanner database role. Refresh any that are
  # already installed, so this deploy never leaves a unit older than its code.
  for unit in tr-clickhouse-operational-ingest.service tr-clickhouse-spanner-delivery.service; do
    if [ -f \"/etc/systemd/system/\$unit\" ]; then
      install -m 0644 \"/opt/tr-clickhouse/clickhouse/\$unit\" \"/etc/systemd/system/\$unit\"
    fi
  done
  set -a
  . /etc/tr-clickhouse-ingest.env
  set +a
  # 001 and 002 are single-node schema files, applied here only for the node-local
  # _staging tables in 002. On a freshly rebuilt node their CREATE TABLE IF
  # NOT EXISTS would create NON-replicated canonical tables, and the drain
  # would write rows that never replicate. Refuse unless every canonical
  # table already exists as a replica (G7 in
  # docs/design/clickhouse-high-availability.md).
  (cd /opt/tr-clickhouse && /opt/tr-clickhouse/venv/bin/python -m clickhouse.require_replicated_tables \
    provider_benchmark_samples provider_analytics_hourly provider_analytics_daily provider_analytics_monthly)
  clickhouse-client --user tr --password \"\$CH_PASSWORD\" --database tr \
    --multiquery < /opt/tr-clickhouse/clickhouse/001_provider_benchmark_samples.sql
  clickhouse-client --user tr --password \"\$CH_PASSWORD\" --database tr \
    --multiquery < /opt/tr-clickhouse/clickhouse/002_provider_analytics_rollups.sql
  clickhouse-client --user tr --password \"\$CH_PASSWORD\" --database tr \
    --multiquery < /opt/tr-clickhouse/clickhouse/010_workspace_directory.sql
  clickhouse-client --user tr --password \"\$CH_PASSWORD\" --database tr \
    --multiquery < /opt/tr-clickhouse/clickhouse/012_activity_generations_workspace_id.sql
  clickhouse-client --user tr --password \"\$CH_PASSWORD\" --database tr \
    --multiquery < /opt/tr-clickhouse/clickhouse/014_reservation_overruns.sql
  # The benchmark reconciler replayed Bigtable history into ClickHouse. The
  # Bigtable analytics backend is retired (2026-09-29) and the archive
  # extraction above never deletes files, so an already-provisioned node
  # keeps the old unit files and modules: stop, disable and remove them.
  systemctl disable --now tr-clickhouse-reconcile.timer \
    tr-clickhouse-reconcile.service >/dev/null 2>&1 || true
  rm -f /etc/systemd/system/tr-clickhouse-reconcile.service \
    /etc/systemd/system/tr-clickhouse-reconcile.timer
  systemctl daemon-reload
  systemctl enable tr-clickhouse-ingest.service
  systemctl restart tr-clickhouse-ingest.service
  # Restart EVERY long-running daemon whose code this deploy just replaced,
  # not only the benchmark drain. On 2026-08-23 this script shipped a new
  # ACTIVITY_COLUMNS allowlist while tr-clickhouse-operational-ingest kept the
  # old module in memory: it silently dropped the new workspace_id key from
  # every payload while systemctl reported active -- a running process says
  # nothing about WHICH code it runs. Timer-driven oneshots pick up new code
  # on their next fire and need no restart. The operational units are guarded
  # on existence because they are installed by a different script (and the
  # postgres variant only exists on the AWS/Azure nodes).
  for unit in tr-clickhouse-operational-ingest.service tr-clickhouse-operational-ingest-postgres.service; do
    if [ -f \"/etc/systemd/system/\$unit\" ]; then
      systemctl restart \"\$unit\"
      systemctl is-active \"\$unit\"
    fi
  done
  systemctl enable --now tr-clickhouse-workspace-directory.timer
  systemctl enable --now tr-clickhouse-overrun-rollup.timer
  systemctl enable --now tr-clickhouse-archive.timer
  systemctl enable --now tr-clickhouse-archive-restore.timer
  systemctl enable --now tr-clickhouse-rollup-hourly.timer
  systemctl enable --now tr-clickhouse-rollup-daily.timer
  systemctl is-active tr-clickhouse-ingest.service
  systemctl is-active tr-clickhouse-overrun-rollup.timer
  systemctl is-active tr-clickhouse-archive.timer
  systemctl is-active tr-clickhouse-archive-restore.timer
  systemctl is-active tr-clickhouse-rollup-hourly.timer
  systemctl is-active tr-clickhouse-rollup-daily.timer
'"

echo "deployed through IAP; TR_ANALYTICS_OUTBOX_ENABLED was not changed"
