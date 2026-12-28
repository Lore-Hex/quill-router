#!/usr/bin/env bash
# Take away tr_generation_by_terminal_at, whose place tr_generation_by_end took
# (docs/design/fast-admission-time-ordered-indexes.md, section 4, step 4).
#
# A statement that names an index that is gone fails. So this asks Spanner's own
# counts first, and leaves the index if it was read in one of the last hours, four
# at the least, or if they can not be had: its one reader came twice an hour. It then
# ends with 1, which fails no deploy, and the next deploy asks again.
set -euo pipefail

PROJECT="${GCP_PROJECT_ID:?set GCP_PROJECT_ID}"
INSTANCE="${SPANNER_INSTANCE_ID:?set SPANNER_INSTANCE_ID}"
DATABASE="${SPANNER_DATABASE_ID:?set SPANNER_DATABASE_ID}"

log() { printf '%s %s\n' "[retire_generation_time_index]" "$*"; }

answer() {
  gcloud spanner databases execute-sql "$DATABASE" --project="$PROJECT" --instance="$INSTANCE" \
    --sql="$1" --format='value(rows[0])'
}

there="$(answer "SELECT COUNT(*) FROM INFORMATION_SCHEMA.INDEXES
  WHERE table_name='tr_generation' AND index_name='tr_generation_by_terminal_at'")"
if [ "$there" = "0" ]; then
  log "tr_generation_by_terminal_at is gone already"
  exit 0
fi

state="$(answer "SELECT index_state FROM INFORMATION_SCHEMA.INDEXES
  WHERE table_name='tr_generation' AND index_name='tr_generation_by_end'")"
if [ "$state" != "READ_WRITE" ]; then
  log "left: tr_generation_by_end can not be read (${state:-no such index})"
  exit 1
fi

# An hour's count is there some seconds after the hour.
use="$(answer "SELECT IF(COUNT(*) >= 4 AND SUM(read_query_count) = 0, 'unread', 'read or unknown')
  FROM SPANNER_SYS.TABLE_OPERATIONS_STATS_HOUR
  WHERE table_name='tr_generation_by_terminal_at'
    AND interval_end > TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL 5 HOUR)")"
if [ "$use" != "unread" ]; then
  log "left: tr_generation_by_terminal_at in the last hours: ${use:-no answer}"
  exit 1
fi

gcloud spanner databases ddl update "$DATABASE" --project="$PROJECT" --instance="$INSTANCE" \
  --ddl="DROP INDEX tr_generation_by_terminal_at"
log "tr_generation_by_terminal_at is gone"
