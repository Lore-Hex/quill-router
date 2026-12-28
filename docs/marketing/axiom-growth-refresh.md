# Continuous Growth Analytics

The four `TR Growth` Axiom dashboards read `trustedrouter-marketing`. They are
separate from the continuously shipped operational `trusted-router-logs` dataset.

Run `python -m scripts.axiom_growth.dashboards --validate` before `--publish`.
The one-million-row input limit applies to each chart source and to the merged
acquisition snapshots. Acquisition rows are split by a stable hash of the
event ID, so later exports of an event stay in the same partition. Each
partition selects the latest export per original grouping key. Visitor counts,
filters, rankings and rates run on the union, not on per-partition totals.
If a named input hits the limit, repartition that input; do not increase the
limit, sample records or silently shorten the reporting period.

## September 16 Incident

The dashboards were backed by a September 11 manual snapshot. Their five-minute
panel refresh only reran queries; it did not import new events. Access permissions
were not the cause. The retained September 11-16 records were backfilled.

Historical browser journey coverage is incomplete from August 23 at 15:56 UTC
through September 4 at 18:52 UTC. Some application logs in this interval contain
only the event name, without a visitor fingerprint or campaign. These cannot be
turned into attributed visits. Usage and observed conversion records still exist
through this interval. Do not call missing browser history zero traffic, or
combine recovered `history.*` milestones with observed conversions.

## Worker

`scripts/axiom_growth/runtime.py` runs as a dedicated Cloud Run job every five
minutes. A one-minute delay, one-hour overlap and daily 24-hour replay allow for
late source delivery. Each backlog run advances at most one day. Outages beyond
source retention fail closed and require a reviewed backfill.

Only changed event, daily usage and journey snapshots are sent. Stable event IDs
and dashboard `arg_max(exported_at, ...)` make retries at-least-once and
query-deduplicated. A partial or failed ingest never advances the checkpoint.
A conditional-write GCS lease prevents concurrent executions. The private state
retains up to 365 days; explicit row and byte limits fail rather than truncate.

Sources are bounded Axiom acquisition queries, allowlisted acquisition and gateway
audit Cloud Logging, and SELECT-only ClickHouse views. The gateway projection
exports content-free first-attempt metadata for observed signup cohorts only.
Daily usage excludes synthetics and retains
the GCP source scope. Workspaces are not people; ambiguous visitor links remain
unattributed. Credit purchases are top-ups, not recognized revenue.

## Access And Cost

The worker identity is `tr-growth-sync`. It has no Spanner, billing or inference
permissions. Its Cloud Logging access is restricted to the `tr-growth-source`
bucket, fed only by the named acquisition-event/audit sink. Its dedicated ClickHouse
user can read only `tr.growth_daily_usage` and `tr.growth_billing_owners`, which hash
identities before returning them. It cannot read the underlying request or
directory tables. Current billing ownership is not historical caller identity;
see [the follow-through contract](attribution-completion.md).

The dataset-scoped Axiom token and dedicated ClickHouse password live in Secret
Manager with dedicated worker access and authorized operator access. No personal CLI credentials ship in the
image. Operator provisioning uses the existing local login; it is never scheduled.
The Axiom token expires in one year and must be rotated before expiry.

The job uses 2 CPUs and 8 GiB only while running. ClickHouse queries use at most
two threads, 512 MiB and 45 seconds. Incremental export avoids reingesting every
historical journey each run. No data goes to Google Ads or another ad platform.

## Release And Recovery

Run repository Ruff, mypy and the full test suite before releasing. Build only
the worker directory with `cloudbuild.yaml`; the image contains four runtime
modules, not operator tools or local caches. Deploy the immutable image digest,
one task, no automatic retries, 540-second timeout, private VPC egress, and the
dedicated service account. The scheduler calls the authenticated Cloud Run job
using a job-scoped invoker identity. There is no public HTTP endpoint.

Bootstrap only once from the validated sanitized cache using
`python -m scripts.axiom_growth.provision bootstrap --cache <path>`. GCS writes
require generation zero and cannot silently replace an existing checkpoint.
Keep source transport and timestamps unchanged when replaying historical data.

The `deploy-growth-sync` workflow keeps the gateway-attempt and billing-owner
collector flags exactly as the running job has them unless the operator picks
`true` or `false` for that run; its summary records the before and after values.
On November 25 the 1 GiB worker stopped committing its checkpoint. It repeatedly
sent data and a heartbeat and was killed for memory before committing. Subsequent
executions sometimes exited successfully only because a stale lease was active.
The worker now shares immutable historical rows, sends at most 500 changed rows
at once, compresses JSON incrementally, and emits the heartbeat **after** the
generation-checked save. The job got 2 GiB. Its row limits, memory, CPU and time
have been raised since ("Growth capacity"). A failed release execution restores the
previous image, CPU, memory, time and collector flags. Verify two advancing committed watermarks and late-day acquisition and
UTC daily usage in Axiom. A successful lease skip is not a completed export.

### Growth capacity

The committed-checkpoint log includes uncompressed and compressed bytes, the
fraction of the highest limit (`max_limit_pct`), the short name of that nearest
resource (`limiting_resource`), gateway cursor lag (`gateway_lag_seconds`,
counted from the run's time while behind the export cursor and 0 otherwise), and
billing-owner directory freshness (`billing_owner_status` and
`billing_directory_stale_seconds`). Those seconds are the run's time less an hour
(`MAX_BILLING_DIRECTORY_AGE`) after the rows' own time, or after the last healthy
read if that was earlier, and never less than 0. They count from the same moment
whether a read failed, gave rows that are too old, or was not made: a replan run
whose saved state still says `current` reports `stale` once its rows are too old,
and leaves the saved state as it is.
Plan-only capacity replans (`growth.source_replanned`) set `"replanned": true`
on `growth.checkpoint_committed` (absent on export runs) and are excluded from
the `growth_checkpoint_committed` metric (`NOT jsonPayload.replanned=true`) so
repeated replans without an export still trip `growth_export_stopped` after an
hour; the limit, gateway-lag, and stale-directory alerts read all lines. At 70%
it logs a warning, and at 85% an alert is mailed; separate alerts are mailed
when nothing was exported for an hour, when the gateway cursor is behind the
export and an hour behind run time, or when the billing-owner directory has been
stale or unavailable for an hour (`infra/growth_export_alerts.tf`). The limits are
500,000 acquisition events, 150,000 usage rows, 300 MB of JSON, 130 MB of gzip,
1,200,000 projection hashes, 50,000 retained gateway audits, 50,000 gateway
milestones, and 50,000 billing owners (matching `MAX_WORKSPACES` in
`clickhouse/refresh_workspace_directory.py`).
Memory and time follow them, so they are raised only with runs at the new ones,
which `scripts.axiom_growth.checkpoint_bench` makes over made-up rows with the
worker's own code. On December 25 it gave, on a computer about 3.5 times as fast
as the job (the time it takes to pack the checkpoint, against the job's own):

| Events, usage rows | Events for each visitor | JSON | Peak memory | CPU, there | CPU, the job's |
| ---: | ---: | ---: | ---: | ---: | ---: |
| 240,000, 38,500 | 3.25 | 130 MB | 1.4 GiB | 10 s | 36 s |
| 499,000, 150,000 | 3.25 | 294 MB | 3.0 GiB | 23 s | 82 s |
| 499,000, 100,000 | 1.05 | 297 MB | 4.7 GiB | 44 s | 155 s |

The live job took 51 to 67 seconds at the size of the first row, so the sources and
the bucket add about 25. The runs leave out what a run can have to do besides: after
an outage it projects the rows once more for each window of gateway audits that it
catches up with, and the billing owners add their rows. So the job may take
540 seconds. Its lease is 600, so a run that is stopped never meets the next one. One
that takes more than 300 makes the next scheduled run skip, and the export is then ten
minutes old and not five. The next raise needs a faster worker, and not only a
larger one.

These go together, and each has a test:

- the limits on the rows and the bytes in `runtime.py`, and `MAX_HASHES` in
  `checkpoint_index.py`, which has to hold twice the events and the usage rows, and the
  gateway's attempts besides;
- the export job's CPU, memory and time in the `deploy-growth-sync` workflow;
- the memory of each other job that reads the checkpoint: the partition shadow
  (`ops/growth-partition-shadow/main.tf` and the workflow), the seed inventory and the
  writer trial (`ops/growth-source-replay`, applied by hand). The shadow's
  component ceiling is `MAX_EVENTS + MAX_DAILY` (650,000) and it projects each
  component in one transaction under working-set and store bounds derived from
  `MAX_STATE_BYTES` (`4 * MAX_STATE_BYTES`). On a full checkpoint near all
  limits with 500,000 events, 150,000 usage rows, 50,000 billing owners, and
  50,000 gateway milestones in one connected component (292.0 MB JSON, 118.4 MB
  gzip, 800,000 hashes), `component_receipt` measured 3.50 GiB peak memory and
  41.4 s local CPU (~145 s at 3.5x), so the shadow job uses 2 CPUs, 8 GiB and
  540 seconds. The
  trial makes the whole export and compares it, so a step of it takes about
  twice the export's time. With one of more than 140 seconds the trial wins
  back no backlog, since only one fits between two of its runs; one that takes
  more than 300 seconds overlaps the next, and one of the two fails: finish the
  trial well before the limits, or make it faster first.

`max_limit_pct` counts all eight limits, and `limiting_resource` names the
nearest limit of what was saved (`state_bytes`, `compressed_bytes`, `events`,
`usage`, `hashes`, `gateway_milestones`, `gateway_audits`, or
`billing_owners`). A read refused for its size never reaches the saved counts,
so the cause of a failure is in the failure's own line (`growth.sync_failed`,
`growth.gateway_collection_failed`, or `growth.billing_directory_failed`, via
its error class and `failed_at`). What stops, and
what to do, depends on which resource is near or over its limit:

- **`events`, `usage`, `state_bytes`, `compressed_bytes`, or `hashes`:** a run
  that would go over any of these fails, and the whole export stops. Cut over to
  the partitioned writer before hitting them, or only raise limits together with
  benchmarked memory, CPU, and timeout updates.
- **`gateway_audits` or `gateway_milestones`:** overflowing either is caught
  inside `collect_gateway`; acquisition and daily usage keep committing, while
  the gateway collector stops advancing (`gateway_status=unavailable`) and the
  writer trial stops receiving reference receipts. When `gateway_lag_seconds`
  reaches 3600 (one hour behind run time while behind the export cursor; one
  slow cycle or a healthy export catch-up where both cursors match does not fire
  it), `growth_export_gateway_stalled` fires (during a healthy replay after an
  interruption, `gateway_lag_seconds` falls from line to line until it catches
  up). Inspect
  `growth.gateway_collection_failed` (`error_class` and `failed_at`) and
  `growth.gateway_replanned` for the failure cause, and `limiting_resource` for
  the nearest saved limit, before raising the audit or milestone bound or
  resolving the source stall.
- **`billing_owners` (and `clickhouse/refresh_workspace_directory.py`):**
  exceeding the worker's 50,000-owner cap or failing to read ClickHouse is
  caught so acquisition and daily usage keep committing with
  `billing_owner_status=stale` (or `unavailable` with no cache). The worker
  treats a directory read as `current` only when the newest
  `billing_owner_observed_at` is at most one hour old
  (`MAX_BILLING_DIRECTORY_AGE`: the 30-minute timer plus up to 5 minutes of
  randomized delay and 5 minutes of timeout gives 40 minutes worst case, leaving
  20 minutes of margin) and at most `MAX_BILLING_DIRECTORY_FUTURE` ahead of run
  start (the 540-second task timeout plus 5 minutes for clock skew). `clickhouse/refresh_workspace_directory.py` logs
  `max_source_rows` and `limit_pct` on every run and writes a `WARNING` to
  stderr at 70%. An hour after the directory was too old
  (`billing_directory_stale_seconds>=3600`), `growth_export_directory_stale`
  fires with the next run that starts and commits: so at the latest with the first
  committed run that started two hours or more after the last healthy read. Check `growth.billing_directory_failed`
  (`error_class` and `failed_at`) on the worker and
  `tr-clickhouse-workspace-directory.service` on the ClickHouse host.

The way on is the partitioned writer, whose steps are in
[axiom-partition-shadow.md](axiom-partition-shadow.md#independent-writer-qualification).
The November incident involved about
126,000 retained events. **The single-checkpoint design is not qualified for
10x sustained volume.** Before reaching a guard, partition event and daily usage
history, keep identity and attribution indexes across partitions, and recompute
only affected journeys. Publish immutable changed partitions before atomically
advancing a manifest; keep the old generation available for rollback. Qualify
the migration against the existing projection in shadow, with 10x retained
cardinality and arrival rate, late and conflicting evidence, crash/replay,
both collectors enabled and two consecutive on-time commits. Replaying into
the production Axiom dataset is not a load test.

The worker does not request website IPs from Axiom or project them from Cloud
Logging unless the operator explicitly sets `GROWTH_WEBSITE_IP_ENABLED=true`
after reviewing dataset access. The recovery deploy does not set this flag.

### Gateway Attempt Recovery

Gateway audits have their own cursor. A stopped audit collector does not stop
acquisition and usage export. The `tr-growth-source` Cloud Logging bucket retains
90 days; verify that setting before relying on historical recovery. A cursor
older than 89 days fails closed for explicit operator recovery, never jumps to
the present, and never fabricates missing starts.

Each scheduled run can replay up to twelve five-minute windows. A window also
re-reads the two minutes before it for late deliveries, but never before
`gateway_settled_through`, the end of the last window read twenty minutes or more
after its end. That history is final and already compacted, and at peak
density an overlap of ten minutes alone held about 14,500 audits, so no window fit
the budget (the cursor stalled at 2026-09-28 06:15Z for a month). Until December 28
the overlap was ten minutes and history was final after an hour: in a burst a run
then read one window or none, and the cursor fell an hour behind. A window ends a
minute before its run, so every audit that comes within three minutes is found, and
a later one only sometimes. The latest of the 58 days before came after 78 seconds.
A window too dense to be read with its overlap is read without it once it is twenty
minutes old, and in halves if it still does not fit. When a tail read near the
present has since settled, it is re-read once, alone, before settled replay
continues; a run that completes only that re-read reports `catching_up` without
moving the cursor. All windows share the existing twenty-page / 20,000-source-record
budget and a sixty-second source deadline. Page requests use at most ten seconds.
This runs off the inference path, with no Spanner access or additional worker.
The writer trial (`ops/growth-source-replay`) must run the worker's own image: it
refuses the receipts of a collector that read other windows.
Dense or slow windows retry next run; incomplete pages never advance the cursor.
The checkpoint keeps completed pairs for ten minutes behind the cursor, longer than
the overlap: a request refused before its workspace was known is attributed by the
next one of the same credential. With the window that is up to fifteen minutes of
audits, about 400 bytes each. The cap of 50,000 (20,000 until December 28) still
fails rather than truncating records.
The source filter and projector read the audit line from `jsonPayload.message`
or `jsonPayload.MESSAGE`: Confidential Space launcher images wrote `MESSAGE`
until VMs picked up a newer image on 2026-10-06. A changed source filter needs
the operator `source-filter` step before the deploy, as above.

Sinks do not route retroactively. Audits written as `message` from 2026-10-06
(VM by VM, starting in us-central1-b) until the sink update on 2026-10-29 never
reached `tr-growth-source`, so gateway attempts for that span are a recorded
coverage gap, and `current` does not mean those attempts were observed. Replay
starts no earlier than `REPLAY_FLOOR` (2026-10-29 20:40Z, just before the first
routed `message` audit): the 2026-09-28..10-06 remainder the stalled cursor still
had to walk would have taken days at the source budget, so the recorded gap
is 2026-09-28 06:30Z to 2026-10-29 20:40Z. Before calling any future recovery
complete, confirm the bucket holds audits for the replayed span.

Buffered evidence is projected before compaction. Completed pairs are retained
for those ten minutes, unmatched records keep the existing three-day horizon, and
first-attempt milestones survive in the compact checkpoint. Expiry follows the
historical cursor while recovering, so wall time cannot erase a historical start
before its matching end is read. Axiom ingest must succeed before checkpointing.

Watch `gateway_observed_through` separately from `observed_through` in
`growth.sync_completed`. `gateway_status=catching_up` means complete historical
windows advanced but the gateway feed is not current. `unavailable` means a source
or safety-bound failure. Only `current` means its cursor reached the cycle target.
Do not call catch-up complete from a fresh acquisition heartbeat alone.

To pause: pause the `trusted-router-growth-sync` Cloud Scheduler job. To roll
back: restore its preceding image digest. Retain the checkpoint; failures are
replay-safe. Never delete the live state to make a failing job look healthy.

Verify two successive scheduled completions, fresh `growth.sync_completed`
rows, a real acquisition event, and updated daily usage before declaring the
feed live. Dashboard stale state and missing-data notices remain visible.

### December 8 checkpoint replay

The export cursor stopped at 14:04 UTC. The last checkpoint used 179,886,105
of the 180,000,000 uncompressed bytes. The exporter sent changed rows before
discovering that the next checkpoint could not be encoded. Every retry
therefore started at the same cursor and could send those same versions again.

The exporter now packs the exact candidate before sending any batch, reuses
those bytes for the conditional save after sink acknowledgement, and only then
publishes success. Compact checkpoints use a versioned dictionary of field
names; absent fields, nulls, row order, fingerprints and delivery hashes are
preserved. The December 8 generation round-tripped to 91,083,658 bytes with
all 235,073 projection hashes unchanged. Row, gzip and JSON limits still apply.
Failure after sink acknowledgement but before a successful remote save can
still cause replay; dashboard queries must continue deduplicating by event ID.

For recovery, pause only the export scheduler. Preserve the original private
checkpoint generation before the first new-format commit. Older workers reject
format 3; never point one at the new checkpoint and reset its cursor. Roll
forward with a compatible reader, or while paused verify a lossless conversion
of the **latest** generation against the old size limits before rollback.
If it cannot fit, stay paused. Do not delete historical Axiom records on the
assumption that every repeat event ID is a duplicate: legitimate corrections
also use the original ID. Resume only after a verified advancing release run.

The acquisition sink uses exact event-name comparisons, not a regex. Reapply
its allowlist with `python -m scripts.axiom_growth.provision source-filter`.
The service allowlist includes `trusted-router-control`, where
`/token-exchange/events` is routed, alongside the public and legacy combined
services. Keep the exact event allowlist in place on every service; including
the control plane does not authorize exporting other control-plane logs.
The sink and worker read query share `model.ACQUISITION_SERVICE_FILTER` so a
collected event cannot be excluded by a stale, independently maintained reader.
An exact match is a read-only no-op, so ordinary worker redeploys need only
`logging.sinks.get`. A changed filter still requires an authorized operator to
apply it; the deploy identity is not granted general sink-update access.
During rollout an overescaped filter was caught by comparing an actual browser
event in the primary logs with the isolated bucket. HTTP success and a worker
heartbeat alone do not prove source delivery.

The optional operator tool `scripts.axiom_growth.alerts` configures a debounced
email monitor for the recipients in `AXIOM_ALERT_EMAILS`. It has not been enabled: notification delivery requires separate
approval. Freshness warnings on all four dashboards are active.

### December 24 gzip limit

The export failed now and then from December 23 at 19:00 UTC and on every run
after December 24 at 04:23 UTC: the checkpoint had grown to 40 MB of gzip, its
limit then. The compact format of December 8 had made the JSON smaller and the
gzip hardly, so the gzip limit came first, with the JSON at 135.5 MB of its 180
MB. The limit is now 60 MB. With the JSON at 135.5 MB the worker's memory peaked
at 1.1 GiB, 8.5 MiB more for each MB of JSON since December 12, which gives 1.5
GiB at 180 MB. A state of the same size whose visitors are nearly all distinct
needs over 2 GiB, so the job has 4 GiB. The slowest run took 98 of its 240
seconds.

An image from before this change cannot read a checkpoint above 40 MB: after one
is committed, roll forward. The seed inventory and the writer trial of
`ops/growth-source-replay` pin images of their own, which the deploy workflow
leaves alone: give both an image with this change before they read a checkpoint,
and apply the trial's 8 GiB, since it holds the seed and the rows that it
rebuilds.

This was room, not a cure: at the growth of the week before, the limits on events
and on JSON would both have been reached around January 5, 2027. They were raised
once more on December 25 ("Growth capacity"), which at that growth is enough until
the first days of February. The partitioned writer must have taken over by then. An
image from before that change reads at most 180 MB of JSON, 60 MB of gzip and
750,000 hashes: after a larger checkpoint is committed, roll forward. That is so
too when the deploy workflow has put the old image back because the first run of
the new one failed: if a larger checkpoint had been committed by then, the old
image cannot read it, so mend the cause and dispatch the workflow again. Give the
seed inventory and the writer trial an image with the change, and apply
`ops/growth-source-replay`, which has their memory and time.

## Dense-source recovery

A requested source window that exceeds a recognized row, query, or pagination
budget now switches the worker into segmented mode. The transition saves only
the query plan under the existing checkpoint generation; it does not ingest,
emit a success heartbeat, or advance an acquisition/usage cursor. Authentication,
incomplete results, and unexpected upstream errors are not capacity signals.

Segmented runs retain the original source quotas and issue at most one
acquisition window and one bounded ClickHouse usage query per execution.
Forward acquisitions alternate with a resumable 24-hour late-arrival sweep.
An older backlog gets priority without erasing the pending sweep. Usage reads
alternate completed live days with a rolling 30-day repair, independently of
the acquisition lane. A dense usage day bisects a stable SHA-256 key range;
only a completely read range replaces its old rows. A failed read or CAS does
not skip a slice. Learned widths are retained. Crossing source retention or
exhausting the smallest slice requires intervention, never dropping data.

`growth.source_replanned` is not evidence of delivery. Its
`growth.checkpoint_committed` line carries `"replanned": true` so repeated
replans do not reset `growth_export_stopped`, while still feeding the limit,
gateway-lag, and stale-directory alerts. Because it commits a new
checkpoint generation without a writer reference, it also breaks any active
independent writer trial's generation chain; start a new trial from a fresh
verified seed after normal advancing runs resume (see
[axiom-partition-shadow.md](axiom-partition-shadow.md#independent-writer-qualification)).
On actual delivery inspect `source_window_mode`, `observed_through`,
`acquisition_repair_next`, `usage_repair_next`, and `usage_live_day`. A partly refreshed day is not a
consistent point-in-time usage snapshot. These source controls do not waive
the separate retained-state limits or the partition shadow promotion gates.

Offline receipt: `python -m scripts.axiom_growth.source_bench` drives 6,300
arrivals per five minutes and 111,000 distinct usage groups per day. Both the
24-hour event sweep and the 30-day usage sweep finished in 248 scheduled
cycles (20h40m simulated) with zero final forward lag. Largest successful
reads were 19,530 events and 28,075 usage groups; eight capacity replans
advanced no cursor. This tests the planner and shard membership, not live
ClickHouse query cost.

Gateway audit replay has a separate budget. If the first settled, forward-only
window exhausts a fresh execution's budget, the worker records a smaller
window for the next execution. It retries at the original cursor; partial pages
never count. A `growth.gateway_replanned` log is a plan change, not delivery.
Reaching the one-second minimum without progress is an operator condition.
Live late-arrival overlap is never shortened. Twelve completed windows can
increase the width back toward five minutes without raising any source limit.
