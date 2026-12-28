# Growth export scale qualification

The five-minute growth job remains the only Axiom writer. Never point the
partition shadow at the marketing ingestion token, Spanner, or the live lock.

The shadow opens a single generation of the committed legacy checkpoint. Every
run it checks all projected acquisition/usage hashes for today and yesterday,
changes only dirty slots, reads changed slots back before committing, and
scrubs one sixteenth of unchanged slots. It separately selects four rotating
source keys, follows their entire retained visitor/account/workspace graph, and
independently reprojects facts, usage and journeys in memory against the
legacy hashes. The first check verifies storage fidelity; only the second
checks projection logic. The shadow compares results under limits derived from
the saved state, while the writer trial is what runs under the incremental
writer's own limits. Nothing but stable IDs, digests and cursors is written
to the shadow bucket. A source-generation race or resource bound fails closed.

The verifier also selects matched and unmatched daily usage when available.
It discards saved billing labels, follows the commercial owner's acquisition
history even if the caller is someone else, and reconstructs attribution using
the committed directory. Logs distinguish a successful directory read from a
stale cached one and report how many usage and ownership links were checked.
This is independent computation, **not** an independent upstream collector:
the checkpoint still supplies the directory. An agreement is not a promotion
receipt for the entire directory, the gateway, or the full history.

The primary records `checkpoint_pack_ms` alongside its existing byte and
utilization limits. Normalized records and digest batches use the fast JSON
encoder in bounded pieces. The legacy serialized JSON and restore format are
unchanged. Shorter write time does not increase the stored-state ceiling.

Immutable pages and a single generation-matched root isolate competing
writers; a committed outbox is drained before a later generation can advance.
Acknowledgement loss may duplicate a physical row, but never changes its stable
ID, body or exported timestamp. A candidate is invisible to delivery. These
are v2 contracts; they do not change v1's existing publication ordering.

## Start the shadow

1. Require a normal green main release of the growth worker through
   **Deploy marketing analytics worker**. Keep both live collector flags.
   Terraform gives the shadow the image the worker runs, and that workflow
   then updates both jobs on every release. **They must run the same code:**
   the shadow recomputes the worker's rows, so on another version it reports
   rows the two label differently as mismatches.
   Before the shadow job exists, that workflow's last step fails with the worker
   already released: go on to step 2.
2. Use the isolated Terraform root in `ops/growth-partition-shadow`:
   `terraform init`, `terraform plan -out=shadow.plan`.
   Inspect the saved plan; no IAM policy replacement or changes to the live
   worker, its token, its scheduler, or its retention are expected. Apply only
   the reviewed plan using a deployment-capable identity. Plan again if the
   worker was released since: a saved plan holds the image it read.
3. Verify advancing `growth.partition_shadow_verified` receipts with nonzero
   checked rows, source generation, and component projection count. Startup
   after a long gap or a new ISO week bootstraps a hash-only namespace.
   Twenty-one-day lifecycle expiry applies only to the separate shadow bucket.
   A stale legacy source is not a successful soak, even if hashes agree.
   On `growth.partition_shadow_failed`, `failed_at` names the code that failed.
   First compare the two jobs' images.
4. To stop, pause only the shadow scheduler. The live job does not consume its
   manifest or any of its data. No Axiom rollback is necessary in shadow mode.

## Load and promotion gates

### Test source-to-destination arrivals

The operator-only `scripts.axiom_growth.partition_e2e` harness creates synthetic
signup and daily-usage cohorts, reads them back from a dedicated Axiom dataset,
projects them with the real incremental projector, commits a generation-matched
GCS root, drains its outbox, and queries every delivered body. It compares every
ID and field with a non-incremental oracle before and after delivery. Each
cycle uses the previous cycle's real GCS state. It cannot target the marketing
dataset, production state bucket, or shadow bucket. Tokens are scoped to the
synthetic dataset, expire after two hours, and are revoked on exit.

Use a private `quill-cloud-proxy-growth-qualification` GCS bucket and
`tr-growth-qualification` Axiom dataset. Both were provisioned with three-day
expiry for synthetic data; do not change live retention. With operator GCS
credentials and the Axiom CLI already authenticated:

```sh
python -m scripts.axiom_growth.partition_e2e --live-isolated --baseline 84 --scale 10
python -m scripts.axiom_growth.partition_e2e --live-isolated --baseline 84 --scale 100
# Use the matching run ID, scale, and baseline from the completed test.
python -m scripts.axiom_growth.partition_e2e --live-isolated --baseline 84 --scale 100 --correct-run RUN_ID
```

Baseline is changed output rows per healthy five-minute cycle, rounded up to
whole three-output cohorts. Measure it again for future runs. The timed path
starts after fixture input is accepted and ends after full destination readback.
The correction exercise updates the oldest cohort, checks the destination and
tests no-op replay. These are real Axiom and GCS network calls. They do not
exercise live ClickHouse, raw Cloud Logging, an independently advancing
commercial-owner or gateway collector, the entire scaled retained history, or
container CPU limits. Do not use them as writer-promotion receipts.

Test the separate concentrated-growth case with
`python -m scripts.axiom_growth.partition_hot_bench --scale 10` (or `100`).
The synthetic target scales 5,556 distinct seven-day usage rows in a single
workspace, the largest measured on Nov 28. It runs the actual projector, disk
store and committed delivery locally. On a guard failure it bisects the input
until even one new row cannot commit; check the previous root remains intact.
This is a retained-state admission test, not a measurement of cloud latency.

For a networked linked-workspace run, use
`python -m scripts.axiom_growth.partition_hot_e2e --live-isolated --scale 10`
or `--scale 100`. It sends the signup and every usage source through the
synthetic Axiom dataset, persists actual private GCS state, drains the outbox
to the isolated destination and reads back every row and journey total. The
last step corrects the oldest usage row and verifies its exact new total and
empty replay. Tokens and retention match the distributed qualification.

The linked-workspace run checks delivered rows against the ordinary journey
projector, updates the oldest usage row at the end, verifies the resulting
lifetime calls/tokens and requires an unchanged replay to produce no output.
Admission alone is not a passing receipt. A run which shrinks an oversized
batch is not proof that the original batch fits within five minutes.

The candidate partitions hot usage membership into 256-ID pages. A day's
usage for one exact caller/marketing-workspace pair supplies one additive
input to the journey projector; actual per-model/provider rows retain their
own IDs, timestamps and amounts. Normal corrections subtract the old values
before adding the replacement. Decoded historical pages are evictable; dirty
writes and manifests remain subject to the original 64 MiB guard.

An ownership or attribution change can legitimately invalidate an entire
workspace. Large rebuilds persist a private candidate and page cursor by root
CAS. While pending, the root advertises only the previous watermarks, and
both new input and outbox delivery are fenced. The candidate driver must call
`incremental_projection.resume_usage_rebuild(backend)` until
`remaining_groups == 0`, then open a fresh transaction and drain the committed
outbox. An interruption before CAS repeats that page; after CAS it continues
with the next page. An unacknowledged delivery can repeat identical physical
rows. Grouped roots require a grouped-format reader; do not downgrade the
reader against those roots. No live marketing writer consumes these roots.

### Audit the running component check at 12 and 72 hours

Use the existing five-minute Cloud Scheduler job; do **not** create a second
writer or scheduler. The read-only audit joins its scheduled Cloud Run executions
to their actual component-verification logs by execution ID. Manual backfills
do not fill missing slots. For the Nov 28 partition release:

```sh
python -m scripts.axiom_growth.partition_soak --hours 12 --start 2026-11-28T23:32:00Z \
  --digest sha256:95e46bb945b822e7caffce28edebb447c21b05ef3c3aef6c2a63e99bbbec33d7
```

Exit 2 means still collecting, 1 means a failed gate, and 0 means all 145
scheduled observations spanning the two boundaries 12 hours apart passed.
Continue collecting the extended 72-hour check (865 observations, `--hours 72`)
on the same schedule; the shorter audit neither stops nor resets it. Allow six
minutes for the final execution and its logs. Archive the result promptly;
execution metadata has finite retention. Missing executions, non-advancing
generations, image changes, stale billing evidence and incomplete receipts are
not green. This certifies **component parity only**. There is no code in this
audit that can promote a writer.

### Compare independent production source reads

The live writer emits `growth.writer_reference_v1` **after** Axiom accepts
its changed rows and heartbeat and GCS commits its checkpoint. It binds
the old/new generation, source ranges and digests, complete retained index
digest, and accepted changed-row digest. It contains no event bodies.

`ops/growth-source-replay` is a separate job. Its identity can query only
the growth log view and read the two specified secrets. The Axiom token is
query-only on the operational source, has no org capabilities and expires
after 48 hours. The ClickHouse role has only the growth views. Never substitute
the live writer identity or its Axiom token. Do not persist production bodies
in the synthetic qualification dataset or in the hash-only shadow bucket.

Provision the temporary token with `python -m scripts.axiom_growth.provision parity-source`
and preserve its non-secret ID for revocation. Apply the reviewed sink filter
and the two-secret monitoring rule before granting runtime access. Initialize the
isolated Terraform root against a release-verified digest; inspect its plan.
It starts with scheduling paused. Run one bounded execution, compare the independently
read source counts **and contents** and inspect its receipt. Leave the schedule paused
on mismatch; increasing the comparison tolerance does not fix a mutable source.
To stop, pause only this job, revoke its token by ID and remove its scoped access.

An independent source match is **not full-writer parity**. A candidate must also
advance its own durable cursor, agree on the complete retained index and isolated
delivered revisions for the same source cut, including deletes and late corrections.
Do not count a source mismatch, absent receipt or reference-only evidence toward
the 12 hours.

### Compact the live checkpoint without switching writers

The live worker can read and preserve either physical format. Inline is the
original JSON map. Compact stores one 32-byte digest per retained event/usage
row in source order, plus explicit ID/digest pairs for every remaining
projection. A checksum binds each value to its ID. Both formats are one
generation-matched, self-contained object. There are no external index objects
to expire, no new IAM and no changes to retention or source cursors.

Deploy the dual reader to the writer and the separate verifier first. Confirm
both jobs' digests, no old execution in flight, successful scheduled parity and
current Axiom receipts. Run the release-matched repair CLI for future repairs.
On the production growth job invoke:

```sh
gcloud run jobs execute trusted-router-growth-sync --project=quill-cloud-proxy \
  --region=us-central1 --args=-m,scripts.axiom_growth.checkpoint_migrate,verify --wait
```

`verify` round-trips the actual candidate through gzip and checks a logical
digest covering every field and ID/hash pair without writing. Inspect its
receipt first. With `compact`, the converter acquires the export lease,
CAS-writes and reads back the new bytes, restores and reads back the *original
bytes*, then reapplies and reads back the same verified candidate. If the lease
is busy or a generation changed, retry between scheduled runs; never force a
write. Confirm two subsequent scheduled commits report compact format and
advancing Axiom and parity receipts. An older reader cannot treat a compact
checkpoint as an empty index: the old top-level watermark is absent.

Rollback software to a known dual-reader image. To restore the legacy format,
use `inline` on that image and verify scheduled commits before deploying any
older image. This re-encodes the **latest** state; never restore a stale
generation over newer activity. If the current data no longer fits the original
limits, inline conversion refuses before writing; keep the compatible reader.
On a process crash or uncertain upload outcome the lease expires and the
compatible reader can use either committed format. This bridge reduces
serialized storage, not the number of retained rows or the live working set;
it does not qualify the partitioned writer.

### Restore the full projection index

After the verified release, run this as a separate execution of the verifier:

```sh
gcloud run jobs execute trusted-router-growth-partition-shadow --region=us-central1 \
  --project=quill-cloud-proxy --args=-m,scripts.axiom_growth.partition_backfill --wait
```

The first invocation freezes **only** the ID/digest pairs of one fresh, committed
checkpoint. Four further executions write its 256 key prefixes and four read
them back using fresh transactions, checking every digest, filter, prefix and
count. Rerun the same command until `growth.partition_restore_progress` says
`phase=complete`. A retry resumes at the last durable root, not today's source
generation. A completed run does not rewrite the index. The UTC ISO week
selects an isolated namespace; a week boundary starts a new drill. It uses the
existing private bucket's 21-day expiry and requires no new IAM or schedule.
The normal parity job and Axiom writer never read this state. This tests the
projection index, not the original event bodies, identity edges, or delivery.

Run `python -m scripts.axiom_growth.partition_bench --scale 10` and `--scale 100`.
This seeds every history row locally, then exercises 12 update/commit/drain
cycles, including compaction. It measures the transport, not Axiom, ClickHouse,
HTTP latencies, or full identity fanout. Synthetic data only.

Before making v2 authoritative, require at least 12 overlapping clean hours
of advancing component **and independent full-writer** evidence on the
qualified code. Start counting at the later of the two first verified slots;
do not credit component-only time. Keep the current writer and its checkpoint
available for rollback. Replaying source data does not undo already-visible
incorrect Axiom revisions. Require all independent collector cursors, complete
projection parity (including current commercial ownership, gateway recovery
and expiration), a bounded resumable initial backfill, and a full five-minute
source-to-delivery workload at target. Require p95 <210s and RSS <1.5 GiB in a
2 GiB container. Exercise crash/replay, conflict, tombstones, stale-writer
fencing and a compensating *visible* rollback against an isolated destination.
A current billing-owner directory carried by the legacy checkpoint is not an
independently advancing billing collector. A successful hash mirror or local
benchmark is not permission to cut over.

### November 28 transport receipt

The busiest of 48 recent production cycles changed 73 projected rows. On a
local disk-backed object adapter, with synthetic payloads and mocked final
receipts, 12 update/commit/drain cycles including forced compaction measured:

| Retained rows | Changes / cycle | p95 | Peak process RSS | Max logical compressed bytes / cycle |
| ---: | ---: | ---: | ---: | ---: |
| 1,886,940 | 730 | 0.53 s | 67.9 MiB | 1,760,381 |
| 18,869,400 | 7,300 | 1.35 s | 146.8 MiB | 17,282,014 |

RSS includes seeding. Time excludes seeding. These are not production timings
or a 100x end-to-end result.

An additional adversarial qualification sent 7,300 independent signups
(7,300 visitors, accounts and workspaces), then corrected every signup. The
unpacked index hit the 2,048-operation guard at only 730 signups. Packed
immutable pages committed 14,600 output changes in 8 object operations for
the first burst (2.18s) and 12 for the corrections (2.79s); identical limits,
local adapter, no production calls. This test does not emulate a cold read of
millions of unrelated pre-existing identity links.

Run `python -m scripts.axiom_growth.partition_bench --scale 100 --mode independent-signups`
for repeated cold cohorts. Before the negative lookup fix the fifth cohort
hit the 96 MiB transaction I/O guard. Index layers now contain a negative
membership filter bound to the immutable page digest. A possible match, or a
legacy layer with no filter, always consults the actual page. Verified packs
evicted from the RAM cache can be reread from a private execution-local
temporary file, bounded by the original transfer budget. On Cloud Run this
scratch space counts toward the container memory limit. It is not persistent
state or an alternative to measuring production memory.
# Independent writer qualification

The existing five-minute component schedule runs the worker's image. A worker
release changes it, so start again any observation window that crosses one. The
production writer emits a hash-only reference after both the delivery ACK and
checkpoint CAS. Neither event starts the independent 12-hour clock.

**Do not start the trial yet.** The writer that it tries reads and writes more in
one transaction as more is stored, and stops at its own limit
(`partition_store.MAX_IO_BYTES`). A seed of about 30,000 landing events of as many
different visitors already does not get through the bootstrap, and production's has
many more. Such a run logs `growth.independent_writer_failed` with
`stage=writer_io_budget`, and so does each run after it. The writer has to do a
bounded amount of work for each transaction first, whatever is stored; the limit is
what the trial is to prove, so it is not raised for the trial.

1. Verify a current source-reader smoke and seed inventory; both must pass.
   A seed with an output ID but no retained input cannot qualify. Never
   populate the candidate's index from the primary writer's output hashes.
2. Review the optional private trial configuration in
   `ops/growth-source-replay/trial.tf`. It is off by default. The trial must
   not send output to the marketing dataset or run under the live writer's
   identity. Check effective bucket access before staging any data. Only
   stage the selected immutable primary checkpoint by GCS server-side copy;
   use destination generation precondition zero and check size and CRC32C.
   If the source generation expired, select and verify a fresh seed before
   starting, never mid-trial. The private trial refuses data 36 hours
   old or older; the bucket schedules object deletion at age two days.
3. Run the manual smoke within 20 minutes of the seed's watermark, and enable the
   `:04 + every five minutes` schedule as soon as it has passed. The primary's
   references name the workspace directory by its hash alone, and only the newest
   version of it can be read. It is replaced every 30 minutes, so each run of the
   trial keeps the version that it finds under `trial-v1/<seed>/owners/`, and a cut
   of an hour ago is replayed with the version of then. Two versions can come
   20 minutes apart, for the refresh starts up to five minutes late and takes up to
   five: runs closer together than that see each of them. After a longer gap one
   can be missing: the trial then logs `growth.independent_writer_failed` with `stage=directory_missed` at every
   run and certifies nothing more, and only a fresh seed helps (step 5). Bootstrap, waiting for a reference, stale catch-up, source-only
   reads and synthetic fixtures are **not** parity receipts. On an unequal
   source cut, preserve the mismatch; do not change the reference to match a
   reread of mutable aggregates.
4. Record the first **scheduled** slot whose run has exactly one
   `growth.independent_writer_verified` receipt, a fresh one, and the actual
   immutable component/trial image digests. (A run that catches up has stale
   receipts before its fresh one, and its slot does not count.) To check
   qualification, run:

   ```sh
   python -m scripts.axiom_growth.writer_soak --writer-start "$FIRST_WRITER_SLOT" \
     --component-digest "$COMPONENT_DIGEST" --writer-digest "$WRITER_DIGEST"
   ```

   It verifies 145 consecutive writer slots on the same seed and generation
   chain, and the component slots bracketing their full twelve hours.
   Exit 2 means pending; exit 1 means missing or failing evidence. A pass
   never updates, stops, or promotes a production writer.
5. If a segmented capacity replan (`growth.source_replanned`) or any other
   unreferenced primary checkpoint commit advances the primary past the
   generation the trial is waiting for, the trial's generation chain is broken.
   Once a `growth.writer_reference_v1` from a higher generation has been
   visible in the log view for 15 minutes (counting from when the trial first
   saw it) and a recheck still does not find the expected generation, the trial
   marks its manifest `phase=failed` (`passed=false`,
   `reason=generation_chain_broken`), logs `growth.independent_writer_failed`
   with `stage=generation_chain_broken`, and exits 1 without accepting any gap
   or relaxing any parity rule. A search that the log view has not finished
   within ten pages is neither a find nor an absence: the trial logs
   `growth.trial_awaiting_reference` with `search=incomplete` and asks again at
   its next run. Each seed writes all of its pages, wire objects,
   and manifest under its own prefix (`trial-v1/<seed>/`, with its manifest at
   `trial-v1/<seed>/manifest`), so the failed trial stays as it is for the
   record and a fresh seed shares nothing with the one before (so it cannot
   reuse older objects near the bucket's two-day deletion age). Each trial also
   stops 36 hours after its seed watermark (a step that ends later publishes
   nothing and gives no parity receipt), well before any of its own objects
   reach two days. To restart: pause the trial schedule, wait for normal
   advancing primary commits, stage a fresh verified seed, set
   `trial_seed_generation` to it, and start the trial.
