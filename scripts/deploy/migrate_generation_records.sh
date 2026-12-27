#!/usr/bin/env bash
# Add bounded metadata-only generation lookup records. Dry-run by default.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=scripts/deploy/_lib.sh
source "${SCRIPT_DIR}/_lib.sh"

APPLY=0
if [ "${1:-}" = "--apply" ]; then
  APPLY=1
elif [ $# -ne 0 ]; then
  printf 'usage: %s [--apply]\n' "$0" >&2
  exit 2
fi

# At most 360 polls with 5-second sleeps, plus RPC time. Both first runs and
# reruns wait so an interrupted run finishes before any reader uses the index.
# A failed read clears state so it is never taken for READ_WRITE.
wait_index_read_write() {
  local name="$1" state=""
  for _ in $(seq 1 360); do
    if ! state="$(gc spanner databases execute-sql "$SPANNER_DATABASE_ID" \
      --instance="$SPANNER_INSTANCE_ID" \
      --sql="SELECT INDEX_STATE FROM INFORMATION_SCHEMA.INDEXES WHERE index_name='${name}'" \
      --format='value(rows[0])')"; then
      state=""
    fi
    if [ "$state" = "READ_WRITE" ]; then
      log "${name} is read-write"
      return 0
    fi
    log "waiting for ${name} backfill (state=${state:-unknown})"
    sleep 5
  done
  log "timed out waiting for ${name} to become read-write"
  return 1
}

exists="$(gc spanner databases execute-sql "$SPANNER_DATABASE_ID" \
  --instance="$SPANNER_INSTANCE_ID" \
  --sql="SELECT COUNT(*) FROM INFORMATION_SCHEMA.TABLES WHERE table_name='tr_generation'" \
  --format='value(rows[0])')"

DDL="CREATE TABLE tr_generation (
  generation_id STRING(128) NOT NULL,
  workspace_id STRING(64) NOT NULL,
  key_hash STRING(128) NOT NULL,
  created_at TIMESTAMP NOT NULL,
  terminal_at TIMESTAMP NOT NULL,
  payload STRING(MAX) NOT NULL,
  end_shard INT64 AS (MOD(MOD(FARM_FINGERPRINT(generation_id), 16) + 16, 16)),
) PRIMARY KEY (generation_id),
  ROW DELETION POLICY (OLDER_THAN(terminal_at, INTERVAL 30 DAY))"

if [ "${exists:-0}" = "0" ]; then
  if [ "$APPLY" -eq 0 ]; then
    log "dry-run DDL: ${DDL}"
  else
    gc spanner databases ddl update "$SPANNER_DATABASE_ID" \
      --instance="$SPANNER_INSTANCE_ID" \
      --ddl="$DDL"
    log "created tr_generation; no existing rows were changed or deleted"
  fi
else
  log "tr_generation exists"
  col_exists="$(gc spanner databases execute-sql "$SPANNER_DATABASE_ID" \
    --instance="$SPANNER_INSTANCE_ID" \
    --sql="SELECT COUNT(*) FROM INFORMATION_SCHEMA.COLUMNS WHERE table_name='tr_generation' AND column_name='end_shard'" \
    --format='value(rows[0])')"
  if [ "${col_exists:-0}" = "0" ]; then
    # Non-stored generated shard for tr_generation_by_end: existing rows are not rewritten.
    COLUMN_DDL="ALTER TABLE tr_generation ADD COLUMN end_shard INT64 AS (MOD(MOD(FARM_FINGERPRINT(generation_id), 16) + 16, 16))"
    if [ "$APPLY" -eq 0 ]; then
      log "dry-run DDL: ${COLUMN_DDL}"
    else
      gc spanner databases ddl update "$SPANNER_DATABASE_ID" \
        --instance="$SPANNER_INSTANCE_ID" \
        --ddl="$COLUMN_DDL"
      log "added tr_generation.end_shard"
    fi
  else
    log "tr_generation.end_shard exists"
  fi
fi

index_exists="$(gc spanner databases execute-sql "$SPANNER_DATABASE_ID" \
  --instance="$SPANNER_INSTANCE_ID" \
  --sql="SELECT COUNT(*) FROM INFORMATION_SCHEMA.INDEXES WHERE index_name='tr_generation_by_terminal_at'" \
  --format='value(rows[0])')"
if [ "${index_exists:-0}" = "0" ]; then
  INDEX_DDL="CREATE INDEX tr_generation_by_terminal_at ON tr_generation(terminal_at DESC) STORING (payload)"
  if [ "$APPLY" -eq 0 ]; then
    log "dry-run DDL: ${INDEX_DDL}"
  else
    gc spanner databases ddl update "$SPANNER_DATABASE_ID" \
      --instance="$SPANNER_INSTANCE_ID" \
      --ddl="$INDEX_DDL"
    log "created tr_generation_by_terminal_at delivery-audit index"
  fi
else
  log "tr_generation_by_terminal_at exists"
fi

end_index_exists="$(gc spanner databases execute-sql "$SPANNER_DATABASE_ID" \
  --instance="$SPANNER_INSTANCE_ID" \
  --sql="SELECT COUNT(*) FROM INFORMATION_SCHEMA.INDEXES WHERE index_name='tr_generation_by_end'" \
  --format='value(rows[0])')"
if [ "${end_index_exists:-0}" = "0" ]; then
  END_INDEX_DDL="CREATE INDEX tr_generation_by_end ON tr_generation(end_shard, terminal_at DESC)"
  if [ "$APPLY" -eq 0 ]; then
    log "dry-run DDL: ${END_INDEX_DDL}"
  else
    gc spanner databases ddl update "$SPANNER_DATABASE_ID" \
      --instance="$SPANNER_INSTANCE_ID" \
      --ddl="$END_INDEX_DDL"
    log "created tr_generation_by_end delivery-audit index"
  fi
else
  log "tr_generation_by_end exists"
fi

if [ "$APPLY" -eq 0 ]; then
  log "dry-run: would wait for tr_generation_by_end to become read-write"
else
  wait_index_read_write tr_generation_by_end
fi
