# The fast path's alerts

W7 of `docs/design/fast-admission-production-rollout.md`. A fast path node
writes each alert as one ERROR entry of the log `fastpath_journal` in
Cloud Logging, with the alert's kind as the entry's label `fastpath_alert`
and the lease or authorization it concerns as `subject` (`writeAlert` in
`fastpath/internal/service`; the node's Ops Agent carries its journal). The
policies in `infra/fastpath_alerts.tf` notify the on-call email, but for the
kinds in `fastpath_alert_kinds_unnotified` (`edge_decide_unavailable`), whose
policy opens an incident at `WARNING` and notifies no one:

- **TR Fast path: KIND**, one policy for each kind below, on its entries.
  Each notifying one notifies at most once per five minutes and, by Cloud Monitoring's
  cap, at most 20 times a day; a policy each, so a kind that keeps firing
  cannot use up another kind's notifications.
- **TR Fast path: subscription lag**, when the stager's subscription's or
  an archive's oldest unacked message stays over ten minutes old for five
  minutes: a reader gone or slow. This one and the four below watch us-east4's
  subscriptions too, whose names end in the region; they are empty until that
  region has nodes.
- **TR Fast path: record subscription lag, one hour**, when the stager's or
  the records archive's oldest unacked message stays over an hour old for
  five minutes (`ERROR`): about fifty minutes past the ten-minute alert if a
  stalled subscription's oldest message ages steadily with continuous
  telemetry, though a backlog can sit above ten minutes for hours before
  reaching one hour (and a gap in the metric can delay either page), on the
  two subscriptions that hold a settled request's published record until the
  stager stages it or the archive writes it. The auditor writes a marked
  settle's generation record and key usage from it. See
  [Record subscription lag at one hour](#record-subscription-lag-at-one-hour).
- **TR Fast path: record subscription lag, seven days**, when the stager's or
  the records archive's oldest unacked message stays over seven days old for
  five minutes (`CRITICAL`): at most 24 days remain before the subscription
  drops the message (a gap in the metric can delay the page). See
  [Record subscription lag at seven days](#record-subscription-lag-at-seven-days).
- **TR Fast path: auditor lag**, when the auditor's subscription's oldest
  unacked message stays over two minutes old for a minute: a member stuck
  on its leases' ordered records while the others go on, or every member
  stuck.
- **TR Fast path: auditor acknowledges nothing**, when messages wait on
  the auditor's subscription at every reading of the last five minutes and
  not one is acknowledged in that time: the whole subscription has stopped.
  After a gap in the metric one reading is enough, so look at the
  subscription's age before anything else.
- **TR Fast path: fleet_audit_stale, no summary**, when no node has
  written the fleet audit's line (each pass's start, its progress every 30
  minutes, its summary) for 90 minutes (a log-based
  metric, `logging.googleapis.com/user/fastpath_fleet_audit_summary`,
  summed over the nodes, absent): no node runs the audit, or the one that
  owns it cannot read the workspaces due. It is enabled with the nodes'
  `fastpath-fleet-audit` attribute (`local.fastpath_fleet_audit` in
  `infra/fastpath.tf`), so it is off while the audit is dark. See
  [The fleet audit](#the-fleet-audit).
- **TR Fast path: record comparer, no window read**, when no node has
  written the record comparer's line (one for each ten minutes of settles)
  for 45 minutes (a log-based metric,
  `logging.googleapis.com/user/fastpath_record_compare_window`, summed over
  the nodes, absent): no node compares, the one that should cannot read the
  members, or a window takes it too long to read. It is on while the pinned
  release compares by itself (`local.fastpath_record_compare` in
  `infra/fastpath.tf`). See [The record comparer](#the-record-comparer).
- **TR Fast path: settle_differs**, when any fast path node writes a
  `fastpath.settle_differs` line to `fastpath_journal` (`fastpath.service`,
  `severity>=ERROR`, counted by log-based metric
  `logging.googleapis.com/user/fastpath_settle_differs`): the edge's settle
  comparison (step 10's, which goes on in step 11 for the reference hundredth
  and for the workspaces that the edge does not answer yet) disagreed with
  Python's answer, charge, winner, or full record. See
  [Edge settle differences (`settle_differs`)](#edge-settle-differences-settle_differs).
- **TR Fast path: heartbeat_differs**, the same for a `fastpath.heartbeat_differs`
  line, or a minute's counts that have one (metric
  `logging.googleapis.com/user/fastpath_heartbeat_differs`): the
  edge's heartbeat comparison (step 13's, which goes on in step 14 for the
  reference hundredth) disagreed with Python's or the front door's answer. See
  [Edge heartbeat differences (`heartbeat_differs`)](#edge-heartbeat-differences-heartbeat_differs).
- **TR Fast path: no settle compared** and **TR Fast path: no heartbeat
  compared**, when for about twelve hours Monitoring has had no point of a node's
  minute line that counts one compared, the same or not (metrics
  `logging.googleapis.com/user/fastpath_settle_compared` and
  `fastpath_heartbeat_compared`, absent across every region in
  `local.fastpath_edge_regions` together): without a comparison there is no
  difference to page on. Each is on while its route is there
  (`terminal_c1_route_enabled`) and its weight is `100`. See
  [Nothing compared](#nothing-compared).
- **TR Fast path: settles answered and none compared** and **TR Fast path:
  heartbeats answered and none compared**, when over the last twelve hours a
  single region answered more than 2,000 settles, or 20,000 heartbeats
  (`logging.googleapis.com/user/fastpath_settle_answered` and
  `fastpath_heartbeat_answered`, `_sum`), and compared none
  (`fastpath_settle_compared` or `fastpath_heartbeat_compared`): watches each
  region on its own while it answers traffic, so one busy region cannot hide
  another that stopped comparing. Each is on with the same route weight `100`.
  See [Nothing compared](#nothing-compared).
- **TR Fast path: second region cell check silent**, when for fifteen minutes no
  node of us-east4 has written a passing cell check line
  (`fastpath cell check: ok=true ...` from unit `fastpath-check.service`,
  metric `logging.googleapis.com/user/fastpath_cell_check_ok`, summed over the
  region's nodes, absent): the second region's front door, owners, peer link,
  publish path, edge-to-router `/health` path, or timer has stopped passing. It
  is enabled only while `google_compute_instance.fastpath_node` has a node in
  us-east4 (`local.fastpath_second_region_has_nodes` in
  `infra/fastpath_alerts.tf`). A single bad minute alerts nobody. See
  [The second region's cell check](#the-second-regions-cell-check).

The auditor's two are tighter than the others' because a member that
stops acknowledging holds its leases' keys shut (the settle log is
ordered), and on 2026-10-26 one did so for 37 minutes before the
ten-minute alert, which then also covered the auditor, fired. See
[The auditor's commit watchdog](#the-auditors-commit-watchdog).

## First, for any alert

Read the entries, from anywhere with logging read access:

```bash
gcloud logging read 'logName="projects/quill-cloud-proxy/logs/fastpath_journal" AND labels.fastpath_alert:*' \
  --project=quill-cloud-proxy --freshness=2h --limit=50 \
  --format='table(timestamp,labels.fastpath_alert,labels."compute.googleapis.com/resource_name",jsonPayload.subject)'
```

A policy that reads the node's own lines (the differences, the silences) has no
such label: its section below has the command.

Then, on a node (one that `gcloud compute instances list
--project=quill-cloud-proxy --filter='name~"^tr-fastpath-[0-9]+$"'` names, by
`gcloud compute ssh NODE --zone=ZONE --project=quill-cloud-proxy
--tunnel-through-iap`, with
`DB=projects/quill-cloud-proxy/instances/trusted-router-nam6/databases/trusted-router`),
the workspace's state and its audit, as `fastpath-p1.md` runs them:

```bash
/opt/fastpath/fastpathctl -database $DB status WORKSPACE
/opt/fastpath/fastpathctl -database $DB -funded CREDITS audit WORKSPACE
```

An alert that touches money, or one whose cause is not plain, ends with the
workspace turned off (`fastpath-turn-off.md`): its requests take today's
path at once, and its leases drain. For the pilot, the control plane's
`TR_FASTPATH_PILOT_ENABLED=false` also sends every new authorize to today's
path (`docs/design/fast-admission-pilot.md`).

## The kinds

The kinds are `fastpath/internal/auditor/alerts.go`'s and the edge's (the
`Alert` constants of `fastpath/internal/edge`); a kind a policy or this
page names does not change.

| Kind | What happened | What to do |
|---|---|---|
| `gap` | A gap in a lease's records stopped it, or its age did though no record is missing. | Turn the workspace off. Then [refill the lease from the archive](#refilling-a-lease-that-stopped-at-a-gap). |
| `audit_fault` | An owner's checkpoint disagrees with its records. | Turn the workspace off and run the audit. |
| `fault_usage` | A charge went past its lease's allocation. | Turn the workspace off and run the audit. |
| `unreadable_record` | The auditor cannot read a record. | Turn the workspace off. Keep the archive's copy of the message for the fix. |
| `unappliable_record` | The auditor cannot apply a record, or a row of a draining lease's drain log. | A record: as `unreadable_record`. A drain-log row: the rows before it are booked, and it and those after it wait, as do the lease's reaps and its close. [The auditor's own line](#the-auditors-own-lines) says what is wrong with the row. Find why the row and its hold in `tr_lease_hold` disagree before changing either. Once they agree, restart the lease's auditor, which reads both again. |
| `record_of_no_lease` | A record names a lease the store does not have. | As `unreadable_record`. |
| `record_of_other_region` | An auditor got a record of a lease whose region is not its own. The subject names the lease. It books nothing of that lease and acknowledges none of its records: they stay in the log, 31 days at most, and the `auditor` subscription's oldest message can page too. | A node without its region's range (`-region-range`) runs, or ran, with a `-region` that is not its own; one with it opens no log but its own region's. Look at every node's settings (`tr '\0' ' ' < /proc/$(systemctl show -p MainPID --value fastpath)/cmdline`) and stop a node that has another: the records that it holds of the others' leases come to the others, which book them. A lease that it was granted itself has the wrong region in its row in `tr_lease`, and no auditor of its own region books or closes it, unless its release is from before this alert: such a one takes the lease for its own, so read each node's release as well. The wrong node may have booked some of its records, and acknowledged those. Leave such a lease as it is, and book or close none by hand: what is booked, what is still in the log and what the archive has are to be put together first, and the way to do that is written and reviewed before it is used, within the 31 days. With two regions, the auditors of the region that the row names may close such a lease without its charges, as its records are in the other region's log: that does not change what to do here, and the records in the log and the archive are what is then left to book it by. |
| `unknown_record_kind` | The stager dropped a record topic message of no kind it knows. | A node on another release is one cause: check that every node runs the pinned release (`fastpath-deploy.md`). |
| `full_record_of_no_authorization` | The stager dropped a full record that was empty or whose authorization names no lease. | Read the subject's records. A winner that needed the record leaves its pack's work waiting, and `pending_work_overdue` follows. |
| `full_record_of_no_lease` | The stager dropped a full record of a lease the store does not have: never granted, or gone seven days after its close with its work done. | The second is the normal end of a redelivery. Otherwise as `full_record_of_no_authorization`. |
| `unreadable_pending_work` | A winner's pending work cannot be read. The subject is its authorization's id in the lease; with `-write-settles` then `pack=`, and `winners=` with how many of the pack's are so, told again each hour. | Its pack's work stays pending and its lease does not retire; with `-write-settles` the pack's other winners are written meanwhile. Money is unaffected. Fix the cause, then the pack completes. |
| `no_boot_binding` | A winner's boot binding is stated by no record. | Its records are written without one, which no boot matches, and its pack completes. Money is unaffected. Find which record or refund left it out. |
| `drain_overdue` | A lease is still draining past its holds' longest life and the grace. | Find why with `status`. A fleet must not stop while it drains (`fastpath-turn-off.md`). |
| `pending_work_overdue` | A pack's pending work was not done in ten minutes; told again each hour until it is. The subject is the pack, `WORKSPACE/LEASE@VERSION`. | The pending worker logs a failed Spanner call by its class alone (`auditor: spanner write records failed: Unavailable`, see [The auditor's own lines](#the-auditors-own-lines)), not the error's text; a pack waiting on a record not yet staged logs nothing. The alerts above, on the same subject or lease, name the causes it knows. `status` shows the workspace's pending packs and staged records; a winner whose full record is not staged waits for it, however late it is, and the pack's other winners are written meanwhile (with `-write-settles`): see [A winner whose record is not staged](#a-winner-whose-record-is-not-staged). |
| `retire_overdue` | A closed lease is kept from retiring past its overdue allowance by an open authorization row: the subject names the lease and one open row that keeps it, never a workspace. See [Retirement overdue](#retirement-overdue). | Check the authorization row named in the subject, whether its settle or reap is stuck, and run `fastpathctl status` for the workspace. |
| `commit_too_large` | A single lease's conservative commit estimate exceeded `store.MaxCommitBytes` (64 MiB, provisional whole-transaction byte budget) or `store.MaxCommitMutations` (60,000 combined buffered-mutation and DML writes), for example an indivisible hand-off manifest with more than 3,331 changed holds. The auditor isolates the lease as a solo one-lease commit (including from `stopAtGap`) so it cannot fail neighboring leases, and alerts once per lease across retries until a later commit succeeds or the lease finishes. The subject is `<lease_id>`. See [Commit budgets, quarantine and repeated commit failures](#commit-budgets-quarantine-and-repeated-commit-failures). | Resolve `<lease_id>` to `workspace_id` via `tr_lease_by_id`, run `fastpathctl -database $DB status WORKSPACE`, and check `fastpath auditor:` (`est_bytes_max`, `est_mut_max`, `actual_mut_max`, `failures`, `failure_classes`, `shape_manifest_100`, `pending_count`, `oldest_delivery_age_ms`) and any `lease_quarantined` alert. If the solo commit landed, money is unaffected; inspect why the lease grew so large. If Spanner rejects it, stop any canary rollout and turn the workspace off (`fastpath-turn-off.md`) if a persistent rejection leaves the lease stuck. |
| `commit_mutation_underestimate` | A successful `Store.Commit` (`err == nil`, transaction tag `fastpath-commit-v2`, `ReturnCommitStats: true`) returned `CommitStats` whose `MutationCount` strictly exceeded the conservative `EstMutations` summed across committed (`Refused == ""`) leases in that batch (including `committed=0` with `actual > 0`, or a batch where another sibling was malformed). The subject is `lease=<id> committed=<n> estimated=<e> actual=<a>` (`<id>` is empty when `committed=0`, a wholly refused batch). See [Commit budgets, quarantine and repeated commit failures](#commit-budgets-quarantine-and-repeated-commit-failures). | Treat as an estimator defect in `fastpath/internal/store/commit.go` (`WriteMutations`) and stop any canary rollout (`fastpath-deploy.md`). Resolve `lease` (when non-empty) via `tr_lease_by_id`, check `fastpath auditor:` (`underestimates`, `est_mut_max`, `actual_mut_max`, `max_batch`, `shape_*`) around the alert timestamp, and check for any other auditor alert or run `fastpathctl -database $DB audit WORKSPACE` if a fault appeared. |
| `lease_quarantined` | A lease hit a request-local or allow-listed commit failure (solo, during solo fallback, or in `stopAtGap`) or an oversized single winner (`ErrWinnerTooLarge`, encoded pack `20 + len(w)` above `store.MaxPackCellBytes`, 10 MiB, on the owner or drain path). The subject is `lease=<id> code=<code>`, where `code` is `errorClass(err)` (`local`, `InvalidArgument`, `FailedPrecondition`, `OutOfRange`) or `pack_cell_limit`. The auditor keeps the lease quarantined in memory so it commits solo without failing sibling leases; transitioning from an ordinary quarantine into `pack_cell_limit` alerts once more with `code=pack_cell_limit`. See [Commit budgets, quarantine and repeated commit failures](#commit-budgets-quarantine-and-repeated-commit-failures). | Resolve `<id>` to `workspace_id` via the indexed low-priority `tr_lease_by_id` query and inspect `fastpathctl -database $DB status WORKSPACE` (the alert carries no workspace ID). Check `code`: ordinary request-local codes clear on the next successful solo commit after repair; `code=pack_cell_limit` has no in-process recovery event once any valid prefix lands, so repair the cause or disable/close the lease, gracefully restart `fastpath` on the hosting node (`SIGUSR1`, drain to zero open leases via `fastpathctl -database $DB node ADDRESS`, wait for the edge backend to report `UNHEALTHY` plus 24 s if the node serves the edge, `sudo systemctl restart fastpath`, verify serving and `/owner/ping` 204), and confirm `pending_count` and `oldest_delivery_age_ms` clear. |
| `commit_failures_repeated` | Auditor commits recorded non-local failures (`nonLocalFailures > 0`, including `malformed > 0` while the context is live, excluding shutdown-canceled calls and request-local errors) in `auditor.SustainedCommitFailurePeriods` (3) or more consecutive active aligned 1-minute `TakeTally` periods (including mixed periods that also had a success; quiet periods neither increment nor reset the streak; a period with `successes > 0` and no non-local failure resets it). Non-local commit errors (`err != nil`) and batch-wide `malformed` results (wrong result cardinality or a zero commit timestamp) drop the entire batch for recovery without acknowledging any deliveries. Otherwise, `malformed` results are validated per entry: a malformed individual entry drops only that lease without acknowledging its deliveries, while valid siblings in the same batch can still commit and acknowledge (and recognized clean refusals drop only those refused leases). In all cases there is no solo fanout and no quarantine. The subject is `periods=<n> classes=<Class:count,...>`. See [Commit budgets, quarantine and repeated commit failures](#commit-budgets-quarantine-and-repeated-commit-failures). | Read `classes` in the alert subject (`periods=<n> classes=<Class:count,...>`) and `failure_classes` on `fastpath auditor:` (the rate-limited `auditor: spanner commit failed:` line can hide one class behind another), and when `malformed` appears check `committed_leases`, `refusals`, and `malformed` to see whether valid siblings were acknowledged. Check Spanner health, high-priority CPU, `fastpath_auditor_lag`, `pending_count`, `pending_bytes`, and `oldest_delivery_age_ms`. Note `DeadlineExceeded` does not fan out or shrink batches. Stop any canary rollout; if every member keeps failing or lag climbs, turn off affected workspaces (`fastpath-turn-off.md`). |
| `record_compare_diff` | The record comparer (`-compare-records`, step 7) found a settle that its lease says won and whose full record in `tr_lease_record`, or whose rows in `tr_gateway_authorization`, `tr_reservation` or `tr_generation`, are not what they should be. The subject is the authorization's id (and `lease_auth=<id>`, the lease's own id for it, when that differs, or alone when no row was found), then `record_missing`, or `row_missing=` with the rows that were missing or not settled when they were read, ten minutes or more after the window ended (one that came late but before that is not told: the settle drain's own alerts tell how late Python's rows are), and then `diff=` with the fields that differ; any of them may be left out. It never holds a value or a workspace. The field says where the two sides were found to differ, not which side is wrong. A settle whose record states its authorization's id in none of its three places for it has no row of Python's compared. One that states more ids than one is compared with the rows of the one whose row carries the envelope sealed for this winner, and the place that is wrong is named. Where no such row's envelope opens, as when its key was retired since, it is compared with the rows of the record's first id alone: a row or a difference of another of its ids is then not told, so read those rows too. Where a payload of the record cannot be read (`record.authorization.payload` or `record.generation.payload` alone), the row's own is held to the same facts in its place. `winner.work` is a winner whose work in the pack is not as the auditor writes it. Its settle counts as untimed. If the work still has its digest the rest is compared as usual; if not, nothing says which record won, whether there is a record or not, and nothing else is named. `winner.est` is a winner that says the lease held other than its envelope was sealed for. `winner.origin` is a winner with an origin though its record is the control plane's short one, which is sent without, or with one other than `sync` though its record is the load generator's, or with a publish time and no origin though its record is a full one, which is sent with one. `record.digest` is a record that is not the one the lease says won, `record.body` one that cannot be read, and `record.v` one whose version is not 1, or that has none and is neither the control plane's short record nor the load generator's. One that begins `lease_record.` is a column of the record's own row in `tr_lease_record`, written by the node that did the pack's work, that is not what the pack says (`boot_binding`: not what the record says); a repeated terminal is answered from those columns, so its answer can be wrong, and the fields named after it say whether a wrong one reached Python's rows. Any other that begins `record.` is a member that is missing or of the wrong kind, all of which are named, or that disagrees with the lease, with the id its authorization's makes for a generation, or with the record's own others; a generation's `requested_model`, `app_id`, `region`, `tags` and `custom_model_id` are held to the record's authorization, and a member Python cannot read a generation without must be there. `record.generation` is a record without a generation. Every settle has one, whatever it charges: with `row_missing=generation` it was lost everywhere, and the customer's activity lacks the request. `record.activity` is the same of its activity event, and `record.benchmark` of its provider sample, which every request has but one whose generation's `app` is `TrustedRouter Synthetic`: the monitor's, by that name or by metadata that says the request is synthetic, whoever sent it. `record.boot` is a record that does not state the id of the boot its request came from, or states another than its authorization's `stage_d_boot_kid`. A generation's four counts of tokens are whole numbers, and one that is not is named though the record and the row agree; so are an authorization's `usage_type` that is not `Credits`, the only one a lease admits for, a `record.usage_type` that is neither `Credits` nor, of a settle that is charged nothing, `BYOK` (the customer's own provider key, which a settle by its model alone comes to where the catalog of the day has that model by no other, though not a stream without a receipt's fee), a `record.estimate` below 0, and a generation whose `synthetic` does not go with its `app`. The rest are columns and payload members of Python's rows that differ from the lease or from the record. `record.authorization.payload.fastpath_envelope` is a record that does not carry the envelope sealed for this winner, so it was written for another, or its envelope was changed, or no key the node takes opens it: a pack whose work was done long after its settle can outlast the key ([fastpath-key-rotation.md](fastpath-key-rotation.md)). The comparer cannot tell which. A key since retired can be the reason only if the authorization was admitted before the time recorded for that key, and the envelope's middle part, which is base64url JSON and needs no key to read, has this winner's id, workspace and lease in `a`, `w` and `l`. Those two do not show that it is the reason, since an envelope that was changed can have them too: only opening it with the retired key does. Until that is done it is a difference nobody has explained; `authorization.payload.fastpath_envelope` is a row whose envelope is not the record's. `record.authorization.payload.fastpath_end_of_life` is an authorization whose end of life is not the one its envelope was sealed with, or that has none: Python tells of a hold that should have ended by it (`leased_reap_overdue`). `authorization.lease_id` is a row that names another lease than the one whose settle won, or none. `authorization.zero_reap_at` is a row that was reaped, though a settle won. A row that is not settled yet is held to what its authorize wrote, and what its settle is to write must be absent or already the record's. A field that ends `.unlisted` is a member whose name the comparer does not know. `record.reservation_id` is a record that names no reservation, though every leased request is admitted with one. The authorization's row names its reservation in its column and in its payload, and Python settles the payload's: where `authorization.reservation_id` or `authorization.payload.credit_reservation_id` says that the two differ, both reservations are compared, and one that is missing may be either. `reservation.idempotency_scope` and `reservation.idempotency_fingerprint` are what a retry of the request is answered from: with a wrong one it is refused, or runs and is charged again. `record.authorization.payload.idempotency_key` is a request without a key, though the authorize gives one to each that came without, or with one that is not as the authorize makes it, stripped and of 256 characters at most, and `record.authorization.payload.idempotency_fingerprint` one without a fingerprint, or with something else in its place: a retry of the first is admitted and charged again, and each of the second is refused, though all the rows agree. The charge is in several places. Held to the lease's books, each by itself: `record.charge`, `record.authorization.finalized_cost_microdollars`, `record.authorization.payload.finalized_cost_microdollars`, `record.generation.payload.total_cost_microdollars`, `record.key_usage.amount` and `authorization.finalized_cost_microdollars`. Held to the record's: `authorization.payload.finalized_cost_microdollars` and `generation.payload.total_cost_microdollars`. The one named is the one that differs. A stream has its prices frozen when it is let in: `record.authorization.payload.pricing_snapshot` is a stream whose frozen prices are not there for each of its candidates, to the byte as both that admit a request write them, and `record.authorization.payload.video_pricing_snapshot` one that has a video's prices too. Neither says by which prices Python billed it: that is for `billing_pricing_snapshot` in `src/trusted_router/stage_d.py`, which reads some other spellings of the same prices, and for the settle in `src/trusted_router/routes/internal/gateway.py`. Python goes by the catalog of the day for prices it cannot use, for a stream with a receipt's fee and for one served at OpenAI's priority tier. `record.authorization.payload.candidate_model_ids` is also a settle served by a model that its request was not let in to, and `record.authorization.payload.candidate_endpoint_ids` a stream without a receipt's fee served at an endpoint that it was not let in to. Anything else that was settled by its model alone can have been served at another endpoint of that model, once its own had left the catalog, the customer's own key among them, and is no difference. How Python prices any other request is not compared: what it charged is held to the lease's books, and all else it wrote to the record. `comparison` alone, or after others, is a record or a row that the comparer stopped at: what it had not come to is not named, so read all of it, and mend the comparer. A leased request's reservation holds no credit, so its `credit_reserved_micro`, `key_reserved_micro` and `actual_micro` are 0 when they are right. | Look at a charge or a `row_missing` first: that can be money. Hold the step 7 match gate. Read the named authorization and lease record by primary key at low priority, and the window's `fastpath record compare:` line. A node gives at most 500 of these two alerts in each half minute it counts, and the first of the other one after those, so at most 1,002 in any 30 seconds, so that journald keeps its other lines: the window's `untold` counts those it held back, and its other counts have them all. Add the cause to the synthetic match corpus before restarting the gate's day. |
| `record_compare_late` | A settle's work was done (`work_done_at` of its pack in `tr_lease_winners`) more than two minutes after a front door began to publish its full record. The subject is the lease's id for the authorization and `lag_ms=<n>`. It is told as the pack is read, so a window read again after a failure tells it again. The owner keeps that time only while `owner.Config.RecordOrigin` is on; the window's line counts those without one as `untimed`. The settles of the second region's minute check are timed as well, though they are not compared (`short_load`): a late one is no customer's, and says that work of `us-east4` is booked late. | Check the auditor's lag, the record topic stager's subscription lag and `pending_work_overdue` alerts around that window's `window_start`, and the line's `over_30s` (30 seconds or more), `over_2m`, `p99_ms` and `max_ms` (both rounded up); `short_timed` and `short_over_30s` are the part of `timed` and `over_30s` that short records are, which the gate's 99% leaves out. |
| `settle_quarantined` | The pending work (`-write-settles`, step 8) kept a settle that its lease says won in `tr_lease_quarantine`, with its record, for a person: it did not write the settle's rows, or (`usage_unbooked`) wrote all but its key's usage. The lease's own books have its charge all the same. Its authorization may be missing, settled or open, whatever the reason says: it is read by its key. The table's key is the lease's id for the authorization. The subject is the authorization's id and `lease_auth=<id>`, that key; or the key alone, when no row is proven to be this winner's by the envelope sealed on it. Then `reason=`, and, where the writer names what was wrong, `diff=` with names of it, as `record_compare_diff` has them, never a value: the first 16 where there are more, and then how many more. A reason is the writer's name for the check that the settle did not pass: `row_missing`, `row_settled_otherwise`, `record_not_its_rows`, `reservation_not_open`, `record_unreadable` or `usage_unbooked`. What each check asks, and every case that ends in its name, is the code's (`settlerows.go` and `compare_record.go` in `fastpath/internal/auditor`, and `fastpath/internal/store/settlewrite.go`, with their tests): the name says which check and `diff=` names fields, not always all of them, and neither says how the rows are, so they are read. Of one, this text says what it is: `usage_unbooked`, the key has no row of counters, and the charge is above zero. Each node's writer tells of at most 500 in each 30 seconds, counted from the first one that it told, and its `settle rows:` line counts the others as `untold`. An alert tells of a writer's result that names a reason, and not of an entry: the result of the writer that wrote the entry, or of another that found the entry there. A writer that stopped before it told leaves no alert of its own and nothing in `untold`. So an entry can have no alert, or more than one. | It is money and a customer's record: take one at a time. Read the entry of `tr_lease_quarantine`, the authorization and its reservation by primary key. `row_settled_otherwise`: the lease's charge is the one that moved credit, so the row or the lease is wrong, and nothing is to be booked twice. `usage_unbooked`: the rows are right and the customer was charged; the key's counters lacked the entry's `winner.charge` when it was kept, so find why: every writer of the key's counter rows is listed in `tests/test_key_limit_writer_inventory.py`. No follow-up of the key's windows was made with it, since its usage was not booked on the key. The entry stays whatever is booked later, and does not say that the usage is still owed. Several at once with one reason, or `envelope` names after a key was rotated ([fastpath-key-rotation.md](fastpath-key-rotation.md)), point at a release or a setting: stop marking new authorizations before anything else. To find all there are, and not only those told of, read the table a page at a time by its key, which holds nothing while all is well. Nothing is mended by hand from this text: a mend is a change of its own ("Mending a kept settle" below). An entry that does not say `usage_unbooked` can go, or come to say another reason, with no mend: so one that is gone does not say that its settle is written. |
| `fleet_audit_fault` | The fleet audit found a workspace whose rows do not keep one of `fastpathctl audit`'s checks: the subject is the workspace, the message the check (`identity`, `winners`, `booked_usage` or `sums`) and its first three problems. See [The fleet audit](#the-fleet-audit). | Money may be wrong: turn the workspace off (`fastpath-turn-off.md`) and run `fastpathctl audit` on it for every problem. `identity` is a credit shard's reservation that its live leases and synchronous holds do not sum to, a lease its donors do not sum to, or debt marks that disagree; `winners` an authorization decided twice, or a lease's packs charging other than it booked; `booked_usage` a shard's usage below what its retained leases booked on it; `sums` sums past int64. Credit rows that are not shards 0 to n-1 fail the `identity` and `booked_usage` checks. The `identity` problem `a row is negative and the rows are not marked`, on a workspace `fastpathctl audit` shows never had a lease, is not the fast path's: it is a shard a synchronous settle overran before the debt rules (2026-10-07), which stays negative until money comes into the workspace or a later settle squares its rows (two such workspaces were enabled on 2026-11-21 when the join balance came down, and faulted at the next pass). The enabler now leaves such a workspace out and turns an enabled one off (`debt_rules` in its report's `excluded` and `would_disable`), so a new fault of this kind on a workspace that has had leases is a writer breaking the rules. To repair one, `scripts/settle_negative_shards.py` (a dry run first; `--apply` is a write to customer credit rows, the owner's to run) covers the negative shard from the workspace's other shards, lowest first, moving `total_credits` alone; then `fastpathctl release WS` takes the `disable`'s hold off and the enabler enables it at its next run. |
| `fleet_audit_stale` | A workspace that the fleet audit has not audited for three hours. The message says which: one with a lease open or draining, whose checks failed at each pass (read the owner's `auditor: fleet audit:` lines) or which the pass's hour ended before (its summary's `leased_audited` below `leased_due`); or one, leased or not, whose checks have not all run at any try for that long. The policy of the same name with "no summary" is the audit itself silent: no line at all, neither a pass's start, its progress every 30 minutes nor its summary, for 90 minutes. | Read the summaries and the failure lines on the node that owns the key. A Spanner failure class repeated by several checks points at Spanner from that node; `the winners check` alone with `DeadlineExceeded` is the list of the workspace's leases, or one of its reads of twenty of them, taking over ten seconds, or cut by the end of the pass's hour (its summary's `took_ms` near 3600000); a line that the time was up before a check was done names the first check that did not get its turn within the ten seconds of the three, or within the hour, or the winners check when its last answer came as the hour ended; passes that never reach every leased workspace mean the fleet outgrew five workspaces a second. Until it is audited, run `fastpathctl audit` on the workspace by hand. |
| `edge_would_admit_python_refused` | The edge's decide shadow (`-edge-decide-shadow`) would have answered an authorize Python refused (a 4xx or its pause 503); the subject names the routing snapshot and edge policy digests, the message the class (`would_admit_python_refused.<status>.<type>`). Nothing was answered: the shadow only observes. For a 400, Python's `gateway.authorize_refused status=400 type=<type> at=<where>` line at the alert's second (Cloud Run logs, `trusted_router.authorize_refusal_log`) names the check that refused: `at=` is the file and line that raised it (the module and line for a refusal raised outside the package, such as FastAPI's for a body it cannot parse), or `schema:<field>:<pydantic error type>` for the request schema; it carries no value from the request, and is written only when a 400 is the answer sent. A `model_not_supported` while a router deploy moves traffic can be the deploy's two catalogs (the 2026-12-28 17:59Z page, three requests in 0.1 s): the revision before it refuses a model that the new one puts on sale, and the edge already has the new one's snapshot. The last `fastpath edge snapshot: poll status=200 outcome=installed` line of the node before the alert has that release as its `source_revision`, the refusal's line is of a revision of the release before, and the model is on sale in the one and not in the other; with any of the three otherwise, go on. Python's credit refusal (402 `insufficient_credits`) has two causes its body cannot tell apart: a workspace whose available credit no longer covers the request's hold (Go has no balance check of its own: the front door's reservation under a lease holds what Go answers, and with no lease room the owner is Busy and the request passes), or a workspace marked in debt, which Go's `workspace.in_debt` gate should have refused within the facts' 15 s age (decision 17). The shadow tells them apart itself: after such a refusal of a request it would have answered, it reads the workspace's credit rows (strong, low priority, begun after the refusal, within its own limiter of five reads a second) and compares them with the hold its decision takes. A refusal that finds no token of the limiter waits up to two seconds for one, holding none of the shadow's jobs or bytes, and the workspace's refusals that come before that read begins share it, so a burst of one workspace's refusals is settled by a handful of reads; workspaces take turns at the tokens (the 2026-12-06 22:36Z pages, `funding=limiter`, were a burst of one workspace out of credit, before a refusal waited). No row marked, and neither a row's available credit nor their sum at or above the hold: the balance ran out, and the class is `funding_unchecked.402.insufficient_credits`, counted and never paged (the 2026-11-15 05:21Z and 2026-11-16 00:42Z pages were both this, each a single request of a workspace nearly out of credit, before the read existed). Anything else stays `would_admit_python_refused.402.insufficient_credits` and pages, the message ending `funding=<why>`, with a `fastpath edge decide shadow funding: class=... funding=<why> hold=... rows=... sum=... most=...` line on the node (`most` is the largest row). `funding=marked`: a row carried the debt mark when the shadow read. The shadow then re-reads the rows as they stood when Go read the facts it decided on. Unmarked then is the lag of decision 17, `funding_lag.402.insufficient_credits`, counted and never paged. Otherwise it pages, the message ending `funding=marked lag=<why>`, the funding line adding `lag=` and, after a re-read, `lag_at=<its instant> reread_rows=... reread_sum=... reread_most=...`. `lag=reread_marked`: marked then too, so Go's gate missed it; `fastpathctl decide off` the workspace and find why. `facts_aged`: Go's facts were over 15 s old by the time it had decided (a request body that came slowly, refreshes that fail), or their read has no known time, or one after the decision (neither should happen), so it made no re-read. `limiter` or `unread`: no re-read, as for `race=` below, but a workspace's waiting marked refusals share theirs. Check those by hand. The quickest sign of no miss is the workspace's next request on the same node passed as `workspace.in_debt` (its per-minute `fastpath edge decide:` line): that settled the 2026-12-07 01:43Z page as the lag, a retry one second later. Otherwise find Python's `billing.insufficient_credits` line at the alert's second (Cloud Run logs, `trusted_router.routes.internal.gateway`) for its `workspace_id`, then read the workspace's credit rows by key as they were 15 s before the alert, a stale read, which works only within the one-day version retention (make it within 24 h of the alert, or Spanner refuses it with FAILED_PRECONDITION): `gcloud spanner databases execute-sql ... --read-timestamp=T --sql="SELECT shard, total_credits - total_usage - reserved AS available, COALESCE(in_debt, FALSE) FROM tr_credit_balance WHERE workspace_id='WS' ORDER BY shard"`. Unmarked then: the expected 15 s lag of decision 17. Marked then too: Go's gate missed it; `fastpathctl decide off` the workspace and find why. `funding=covered`: unmarked, and a row or the sum covered the hold when the shadow read, moments after Python refused. Python's internal 402 names a read of the credit rows its refusal stands on (`X-TR-Credit-Refusal-Read`, `docs/design/fast-admission-e2-decide.md` §11): `read=remembered`, the snapshot that refused a workspace the process remembers as exhausted; `headroom`, the snapshot that proved several rows exhausted; `heal`, the debt-mark snapshot after a one-row workspace's refused transaction, which is not the read that decided (the conditional UPDATE decided at its own instant and reads nothing) but a read after it, before the answer; each with its `read_at`; or `rebalance`, the rebalance's locked read, which has none and reads no debt mark. With it come the hold it was held to and the rows' count, sum and largest row. The later lease read of `fastpath_lease_headroom_503` is never the one named. The shadow settles the refusal by it: Python's read counting the rows the shadow's read found, held to the same hold, neither a row nor the sum reaching it, and, for a snapshot, the same rows re-read at exactly its `read_at` as many, unmarked and short too, is a hold released or credit added between the two reads, `funding_race.402.insufficient_credits`, counted and never paged (the 2026-11-18 07:42Z page was this: 32 rows, a hold of 82,074, the shadow's sum 87,331, while the workspace's other requests' settles swung its sum by tens of thousands of microdollars a second; `edge_funding_race` watches their rate). Anything else but a mark that had gone (`reread_marked`, below) still pages, the message ending `funding=covered race=<why>`, the funding line adding `race=`, `python=<read> python_at=... python_hold=... python_rows=... python_sum=... python_most=...` and, after a re-read, `reread_rows=... reread_sum=... reread_most=...`. `race=none`: the 402 named no read, a Python deploy without the header, a refusal no read followed (one retried after a stale debt mark was healed), or a snapshot whose read timestamp the client did not keep. `malformed`: not in Python's form, a read of a name Python does not write, or a locked read with a `read_at`. `read_at_none`: a snapshot named without its `read_at`, which Python never writes. `rows`: Python's read, or the re-read at its `read_at`, counted other rows than the shadow's read found; Python's `headroom` and `rebalance` reads cover only shards 0 to n-1 of the count it holds, so a cached count behind the rows, or rows left past it, shows here: compare `python_rows` with `rows` and read the workspace's rows and its credit account's `shard_count`. `hold`: Python held its read to another hold than Go's decision; compare `python_hold` with Python's `reserved_microdollars`, a parity difference in the reservation. `python_covers`: Python's own read reached the hold and it refused all the same; for `heal`, a hold released between the transaction and its snapshot, otherwise Python's first refusal of a workspace with several rows (it goes by their signed sum, so one row can cover the hold beside one that owes) or a Python-side refusal to investigate there. `reread_covers`: the rows at Python's own `read_at` are not what its figures say, a Python-side defect to investigate. `reread_marked`: they carried the debt mark then, and no more at the shadow's read. The shadow then re-reads them as they stood when Go read its facts, as for `funding=marked`: unmarked then is `funding_lag`, counted and never paged (the 2026-12-28 09:06Z page was this, a mark that stood for about ten seconds, before that re-read was made); otherwise the message ends `race=reread_marked lag=<why>`, and `lag=` is read as it is there. The line's `reread_...` are then the rows at `lag_at` where it has one (none beside `lag=unread`), else those at `python_at`. `limiter` or `unread`: no re-read. `unread`: it failed, was late or panicked. `limiter`: it had not begun within two seconds of the refusal, or the node was stopping. The re-read takes a token of the same limiter, and since each refusal's is at its own `read_at`, none is shared, so a burst of more than about ten covered refusals still reaches `race=limiter`, and pages; so does a covered refusal whose first read outlasts the two seconds. `race=limiter` at a node's restart or deploy is the stop: look at the workspace's other refusals. Read the rows at the alert's second with the same statement, and Python's line's `reserved_microdollars`, the request's own hold (not a balance; the line logs none). Not Go's gate. `funding=unread`, `limiter` or `no_reader`: the shadow made no read (`unread`: a failed or late one, or one that panicked; `limiter`: its read had not begun within two seconds of the refusal, since about ten others were ahead of it, or the node already held 4,096 unsettled refusals or 512 of the one workspace's, or the node was stopping; `no_reader`: a node started without the reader); triage by hand as for `marked`, at the alert's second and 15 s before it. A 402 of another type, and one whose body the shadow did not read (`.402.unread`), are never read against the rows and page as before. Python's per-key in-flight 429 (`rate_limited`, "Too many concurrent requests for this API key" at the policy's `gateway_authorize_max_in_flight_per_key`, or "Too many concurrent reserves for this API key" while a reserve of the key runs around its workspace queue and Python narrows that limit to 2: one Python process's count of one key's authorizes), read through, is never this alert (one whose body the shadow did not read is never matched as this gate: it is `would_admit_python_refused.429.unread` and pages unless it is for an enforcing windowed key with no window verdict, which is `window_unchecked.429.unread`, or a window or cap pass supersedes it as `passed.<reason>`): for a comparison that would otherwise admit (after the pipeline, key window and key cap checks; a pipeline pass stays `passed.<reason>` or `stale.<reason>`, and a shadow key window pass `passed.key_window.*` or key cap pass `passed.key_cap.*`, with key cap also superseding key window, runs before `inFlightAgreed` and supersedes it even with the refusal read through), it is `passed.inflight.key` to a request the decide path passed at its own in-flight limit, and `inflight_unchecked.<pass>` (`inflight_unchecked.not_decided` with no decide path) to any other (passed at another step: after the gate, such as `owner.*`, `budget.spent`, a window or `insert.*`; before it, such as `decide.off`, or `workspace.not_enabled` when the node's copy of the switch turns the workspace off; or not decided), both counted and never paged, since Go answered nothing and holds a slot only while it decides a request, so the key's requests it passed were in Python's count and never in Go's (`docs/design/fast-admission-e2-decide.md` decision 14, §11; the 2026-12-13 00:55 UTC pages, 140 lines in three minutes, were the narrowed gate during one key's burst, before the shadow knew its message). Many of them are one hot key against busy Python instances, decision 14's per-process count; Python's `billing.authorize_admission_limited` and `billing.authorize_reserve_backpressure` lines by Cloud Run instance show which. A spend-window 429 (`key_window_limit_exceeded`) of a key whose rows the shadow read and would admit is a race candidate when the 429 names a window whose limit Go holds, with that limit, and a `RateLimit-Remaining` below what Go's rows leave there. That alone proves nothing, so the shadow re-reads the key's rows at Python's own read timestamp (`X-TR-Key-Window-Read-Timestamp`) after Python's answer. Only if Go's re-read at that timestamp leaves exactly Python's remaining is the race confirmed (a settle landed between Go's first read and Python's): `window_race.429.key_window_limit_exceeded`, counted and never paged here (`edge_window_race` watches its rate). Any other remaining, whether above or below Python's, refutes it (Go's reading or arithmetic differs from Python's on the same rows): this alert (`race.refuted`). If no re-read settles it (a missing or malformed read timestamp, the limiter, a failed or late re-read, rows that do not give the window, or a window reset at or before Python's read or now), it is `window_race_unconfirmed.429.key_window_limit_exceeded`, and it pages here too, since it cannot be told from a defect. Each candidate is traced on its own line (`fastpath edge decide shadow window race: class=... key=<first 8 of the key hash> window=... go=<first remaining> reread=<re-read remaining, -1 for none> python=... gap=...`). The message carries the window counts (`windows=`, `race.confirmed`, `race.refuted`, `race.unconfirmed.<why>`). | Before I2 this blocks turning decide on. A window refusal that pages, with `race.refuted` or the same inputs as Go, more remaining, another limit or a window Go holds none for, is a parity bug in the window check (`docs/design/fast-admission-e2-key-windows.md` §4.4, §8.3); set `fastpath_pilot_key_windows` back to off if it is `enforce`. With `race.unconfirmed.<why>`, read the race line and the window counts: `limiter` or `unread` repeated means the shadow's reads are starved or failing, and `reset` is a window boundary between the reads, which explains itself. A refusal for a key or workspace changed within the facts' 15 s age is the expected revocation lag (decision 17); otherwise find which gate Go missed (`docs/design/fast-admission-e2-decide.md` §3, §11) and, if any workspace decides already, `fastpathctl decide off` it. |
| `edge_decide_unavailable` | In the last period (a minute) the edge's decide path (`-edge-decide`) answered an authorize with decision 1's 503: its insert's outcome not known, its hold kept. The message counts them by the insert's gRPC code. | Read the codes as the transaction's errors, not causes (`fastpath/internal/store/gatewayauth.go`, `ClassifyInsert`): an unavailable answer is one whose read-back did not find our row, and the commit may or may not have applied; the enclave's retry finds the row through Python's replay if it did. `failed_precondition` can follow a re-sent commit Spanner no longer remembers, one that applied included, and does not establish clock skew: the reservation's `created_at` is the commit's timestamp, so a node clock ahead does not by itself fail the insert (`docs/design/fast-admission-e2-decide.md` §8.4). `deadline_exceeded` can be the local 1.5 s deadline or a deadline error the transaction returned; failures the client retries can exhaust the local deadline. Several nodes at once point at what they share, Spanner among it, without proving it. For sustained answers (`edge_decide_unavailable_sustained`), `fastpathctl decide off` the deciding workspaces, then find the cause. Its policy opens an incident, at `WARNING`, and notifies no one (`fastpath_alert_kinds_unnotified` in `infra/fastpath_alerts.tf`): each such answer is Python's retryable 503 with the hold kept, as Python answers its own, and the sustained kind notifies. One period alone needs no response. Seen so far: Spanner calls stalling for one to fifteen seconds, the switch reads of the same seconds timing out (`service: reading the fast path's switch: ... DeadlineExceeded`). On one node with the other node and Spanner's own latency (`spanner.googleapis.com/api/request_latencies`) normal (2026-11-21, 2026-11-30: the insert's read-back right after it found no row in tens of milliseconds), or on both nodes at once, a stall they share (2026-11-26, where the node with less traffic that minute answered none unavailable). Each was one period, the next clean, and the enclave's retry was answered. Stall hardening does not add a second insert attempt (per `docs/design/fast-admission-e2-decide.md` decision 1, an unknown outcome stays a retryable 503 with the hold kept), so the first insert that lands on a newly stalled Spanner connection can still time out at `1.5 s` and raise this alert. Lowering the Spanner client's keepalive ACK timeout (`-spanner-keepalive-timeout`, default `5s`, paired with Spanner's `120s` ping interval; on Linux gRPC also sets `TCP_USER_TIMEOUT` to this value instead of `20s`) closes a TCP-blackholed connection in about `5s` instead of `20s`, cutting the window in which later inserts land on the same dead connection and trigger `edge_decide_unavailable` or `edge_decide_unavailable_sustained`. (Keepalive does not help a single hung stream on a live transport, or an HTTP/2-silent connection where TCP still ACKs before the `120s` ping interval.) Because the switch read now bounds its first try with `-switch-attempt` (default `500ms`) and retries once inside its `1s` budget, single-connection stalls are far less likely to log switch-read `DeadlineExceeded` lines beside this alert; the absence of switch-read timeouts no longer rules out a single-connection stall. To turn each part off, start the node with `-spanner-keepalive-timeout 0` (leaves `spanner.NewClient` at its defaults) and `-switch-attempt 0` (tries each switch read once up to `1s`). |
| `edge_decide_unavailable_sustained` | Unavailable answers in three periods with no 200 between them (a period that answered nothing neither adds to the run nor ends it, so a fault under sparse traffic is seen): a cause that persists, not one lost commit. | `fastpathctl decide off` the workspaces deciding (or `decide-off-all`, `fastpath-turn-off.md`) at once, then find the cause by code as for `edge_decide_unavailable`. Their requests pass to Python while it lasts. |
| `edge_decide_pass_slow` | A request the decide path passed spent over 1 s at the edge before it was forwarded (`at_edge`), or Python's answer to it, or the edge's failure to reach Python, came over 25 s after it arrived (`in_all`); decision 12's budgets. A pass slow at the edge only by its body's read (that read its longest phase, and what followed it no more than 1 s) raises it only beside another `at_edge.body` pass on the same node within ten periods (`SlowBodyPeriods`: the period (a minute) and the nine before); one alone is counted in the decide line and pages nothing. A pass slow at the edge only by its boot phase (from the end of the body's read to the end of the boot check, as its longest phase, with its time outside that phase no more than 1 s) raises it only beside another `at_edge.boot` pass on the same node within ten periods (`SlowBootPeriods`: the period and the nine before); one alone is counted in the decide line and pages nothing. A lone `at_edge.body` or `at_edge.boot` count in a period still pages at once when that pass's time outside the phase was over 1 s (it is then the edge's own, for example a 1.1 s body followed by a 2 s boot timeout, counted under `at_edge.boot`), or when `in_all` is set. Every page appends two recent counts (`at_edge.body in the last 10 periods` and `at_edge.boot in the last 10 periods`). They tell whether the pairing rule qualified, not always which rule or request caused the page: `slowOwn` is not logged (`fastpath/internal/edge/decide_path.go:316,519-528`), and `in_all` is recorded when Python answers or cannot be reached so it can land in a later period than its `at_edge` (`fastpath/internal/edge/decide_path.go:1056-1059`). When a phase count is 1 and its recent count for that phase is 1, that phase's pairing did not qualify, so the page came from time outside the phase (`slowOwn`), `in_all`, or another count in the same period (`at_edge.decide`, `at_edge.admit`, or the other phase pairing); when a phase count is at least 1 and its recent count is 2 or more, pairing qualified (though `slowOwn` or `in_all` may also have fired in the same period), whereas a recent count of 2 or more with a current-period phase count of 0 does not pair on its own. Both ten-period windows (`bodySlow` and `bootSlow` in `fastpath/internal/edge/decide_path.go:299-302`) are per node, and body and boot passes do not pair with each other: slow passes on different nodes do not pair with each other (a single slow boot pass on each of two nodes shows only in the decide lines and `fastpathwatch edge`), though any one node with two of its own within ten periods still pages. Lone ones of either phase at least ten periods apart never page, however often they recur (for each phase separately on a node, at most six an hour on average over a sustained run, and up to seven in a rolling hour; events 9 minutes and 1 second apart can occupy periods ten apart and fail to pair); they show only in the decide lines and `fastpathwatch edge`. A recurring single-node fault whose slow boot reads come ten or more periods apart pages nothing through this alert (the positive boot cache lasts ten minutes, so that cadence is plausible), and shows in the decide lines and `fastpathwatch edge`. | `at_edge` is the total; each such pass is counted again under the phase of its time at the edge it spent the most time in (the longest phase, not the one in which it crossed 1 s; `slowPhase` in `fastpath/internal/edge/decide_path.go`), so the phase counts add up to `at_edge`. `at_edge.body`: reading the request's body from the balancer, which waits on the caller and the path from it; a slow caller, a path that stalls, or a congested node, and on one node only, that node. It pages when another `at_edge.body` came within ten periods on the same node, when what followed the body's read was over 1 s (the edge's own), or when `in_all` is set. To place one, find the call in the balancer's request log (`resource.type="http_load_balancer"`, backend service `tr-fastpath-edge-backend`): `latency`, `remoteIp` and its region, and `serverIp`, the node. The log keeps every call of 1 s or more and every failure, and 10% of the faster successes (`infra/logging_sampling.tf`, `sample-edge-lb-request-successes`), so the slow call is always there and the node's other calls of the same seconds are that sample. That `latency` includes the edge's own time, so it places nothing by itself. The stall was outside the edge either when the node's CPU was low that minute and the log shows the node answering its other calls of the same seconds at their usual latency, or when the same caller stalled through the other node too; when neither can be shown, take it for the node's. A lone one whose time after the read was no more than 1 s (and without `in_all`) pages nothing and needs no response; if a lone `at_edge.body` appears in a page and `at_edge.body in the last 10 periods` is 1, `at_edge.body` pairing did not qualify, so something else raised the page (time after the read over 1 s, `in_all`, which can belong to a pass whose `at_edge` was recorded in an earlier period, or another count or pairing in the same period; `slowOwn` is not logged, so counts alone do not always pick out the request); inspect the rest of the pass rather than dismissing it. At a rollout gate it is placed this way, or counts against the gate. 2026-11-05, outside the edge: a 4.2 s authorize from a europe-west4 enclave, while the node (CPU about 2%) answered a us-central1 caller in 0.18 s two seconds into it, and another europe-west4 enclave's call through the node that started with it took 0.59 s. `at_edge.boot`: measures from the end of the body's read to the end of the boot check (`read` to `checked` in `fastpath/internal/edge/edge.go:485-513`, `{SlowPhaseBoot, m.read, m.checked}` in `fastpath/internal/edge/decide_path.go:431-442`). That covers `verdictOf` and `boot` (`fastpath/internal/edge/edge.go:710-785`): the path check, boot header parsing, the boot cache lookup under `e.mu`, the Ed25519 signature check, any scheduling or GC delay, and, on a cache miss, the Spanner read (`ReadBoot`, request tag `fastpath-read-boot`, `fastpath/internal/store/boot.go:48-55`), bounded by `BootWait` (`-edge-boot-wait`, 2 s, `fastpath/internal/edge/edge.go:238-243`) and kept `BootTTL` (10 min; a boot not found a tenth of that, `fastpath/internal/edge/edge.go:235-237`), so even a cache hit can qualify and each cached boot is read again after ten minutes on each node. On a cache miss, the boot read now bounds its first try to `-edge-boot-attempt` (default `500ms`, `fastpath/internal/edge/edge.go:752-762`) and retries once under the rest of `BootWait` if the first try times out (a fresh `client.Single()` advances the 4-channel pool round-robin, so the retry normally goes to another connection). When the first try stalls on a bad connection and the retry answers at normal latency (tens of milliseconds), the boot check finishes around `530ms`, under `SlowAtEdge` (1 s) and with about `970ms` of `DecideBudget` (1.5 s) left, so the request is neither counted `boot.unread` nor counted under `at_edge.boot` toward `edge_decide_pass_slow`. Lowering `-spanner-keepalive-timeout` (default `5s`, paired with Spanner's `120s` ping interval; also Linux `TCP_USER_TIMEOUT`) also closes a TCP-blackholed connection in about `5s` instead of `20s`, shortening the window in which cold boot reads hit a dead channel. If both tries time out (a Spanner-wide stall, or concurrent calls advancing the round-robin back onto the stalled channel), the read still ends at `BootWait` (2 s), leaving decision 12's budgets intact, and still counts under `at_edge.boot`. To turn each part off, start the node with `-edge-boot-attempt 0` (tries each boot read once up to `BootWait`, as before) and `-spanner-keepalive-timeout 0` (leaves `spanner.NewClient` at its defaults). A slow `at_edge.boot` pass is most likely the Spanner read on a miss, not always. A lone `at_edge.boot` whose time outside that phase was no more than 1 s (and without `in_all`) is counted in the decide line, pages nothing, and needs no action (the request goes to Python, so nothing is admitted unchecked). If a lone `at_edge.boot` appears in a page and `at_edge.boot in the last 10 periods` is 1, `at_edge.boot` pairing did not qualify, so something else raised the page (time outside the phase over 1 s, counted as the edge's own by `ownSlow` in `fastpath/internal/edge/decide_path.go:450-459`, `in_all`, which can belong to a pass whose `at_edge` was recorded in an earlier period, or another count or pairing in the same period; `slowOwn` is not logged, so counts alone do not always pick out the request); do not dismiss it. Two `at_edge.boot` passes on the same node within ten periods page; the windows are per node (and body and boot passes do not pair), so slow boot passes on different nodes do not pair with each other and stay only in the decide lines and `fastpathwatch edge` while each node has at most one in ten periods, though any one node with two of its own still pages. For either a paired page on one node or repeated `at_edge.boot` counts seen across nodes in the logs, check Spanner first as the most likely cause: `ReadBoot` (`fastpath/internal/store/boot.go:48-55`) calls `ReadRowWithOptions` (a read, not a query), so Spanner's query statistics do not show it. Inspect `SPANNER_SYS.READ_STATS_TOP_MINUTE` (and the 10-minute and hour tables, `SPANNER_SYS.READ_STATS_TOP_10MINUTE` and `SPANNER_SYS.READ_STATS_TOP_HOUR`) by request tag `fastpath-read-boot`; those tables report CPU and wait components, not end-to-end latency. No log gives the boot read's own latency: the decide line counts passes, not durations, and `boot.unread` counts boot reads that failed, immediate errors and 2 s timeouts alike (`fastpath/internal/edge/edge.go:718-721`), so it is evidence of a failing read, not a measure of one. For elapsed time read the node's slow-pass timing lines (`fastpath edge pass slow`, below), whose `edge_ms` is the pass's whole time at the edge, not the boot read's, and look for a Spanner incident. `at_edge.decide`: the decide pipeline, which reads only what the node holds in memory; one is CPU starvation or a GC pause, and several mean the node is overloaded (read its CPU). `at_edge.admit`: the admission after the decision, where the owner's admit or the insert ran to its budget (or an enforcing windowed key's window read, or a capped key's cap read); the decide line's `passed` counts of the same minute (for example `budget.spent`, `insert.*`, `owner.*`, `key_window.unread`, `key_cap.unread`) say which. A pass with none of those reasons beside it is slow in its body, its boot or the pipeline, which the phase names. Lines from before the phase counts carry `at_edge` alone. `in_all`: the enclave had already given up the attempt; with `at_edge` beside it, `fastpathctl decide off` until the edge's time is found. Alone, look at the period before too: `in_all` is counted when Python answers or cannot be reached, so a pass that spent its time at the edge just before a period's end shows `at_edge` in that period and `in_all` alone in the next. Then read the pass's slow-pass timing line (below): `conn_ms` and `write_ms` are the edge's connection to Python and its write of the request, and only `python_ms` is the wait for Python's response headers. Python was slow only when `python_ms` holds the time; a stalled write can fail after 25 s with `status=unreached` and `python_ms=0`, and any `unreached` pass needs its connection and write read before anyone is blamed. The shadow alone gives no baseline for this kind: only the decide path (`-edge-decide`) counts passes, so it first fires at I2. |
| `edge_decide_window_unread` | In the last period more than 1% of the decide path's window reads (at least three) failed or ran past their 300 ms budget, so those enforcing windowed keys passed to Python (`key_window.unread`; `docs/design/fast-admission-e2-key-windows.md` §4.2). The message carries the period's window counts. | Nothing was admitted unchecked: each such request was Python's to answer, so money is not at risk, only coverage. Read the decide line's `windows` latency buckets of the same minutes, and Spanner's read latency for `tr_key_limit` (request tag `fastpath-read-key-windows`). Several nodes at once point at Spanner. If it persists, publish the edge policy without `fastpath_pilot_key_windows` (the setting back to `off`, seen within the policy's 60 s): every windowed key then passes `key.key_window` before any read. |
| `edge_decide_cap_unread` | In the last period at least three of the decide path's checks of capped keys went unread, more than 1% of the reads it made, and the edge passed those keys to Python (`key_cap.unread`; `docs/design/fast-admission-e2-soft-caps.md`). The read failed or ran past its deadline (300 ms, or what is left of the request's own budget if that is less), or the edge has no reader (then the counts have `unread` and no `reads`, and the message sets the unread checks against themselves). The edge makes these reads only while `TR_FASTPATH_PILOT_SOFT_CAPS` is `enforce`. The message carries the period's cap counts. | Nothing was admitted unchecked: each such request was Python's to answer, so money is not at risk, only coverage. Read the decide line's `caps` latency buckets of the same minutes, and Spanner's read latency for `tr_key_limit` (request tag `fastpath-read-key-cap`). Several nodes at once point at Spanner. If it persists, set `TR_FASTPATH_PILOT_SOFT_CAPS` back to `off` and deploy the control plane; the edge sees it within the policy's 60 s, and then reads no capped key's rows to answer for it: Python answers them all. The decide shadow reads them under the same tag, under `shadow` and under `enforce`, and its reads don't count here. |
| `edge_window_race` | The decide shadow's confirmed window races (`window_race.*`, each confirmed by a re-read at Python's own read timestamp that left exactly Python's remaining) ran past what a read race explains: over the last hour, more than 0.05% of its window reads (and at least 3 races), or one key more than 3 times (the message names the key by the first 8 characters of its hash). The alert is raised at a period's close only when the hour's figures change (the hour's condition or its rate condition newly holds, or the period just closed added a race that counts toward the rate or toward a key's repeats), not each minute, and each message names how many of the hour's periods the races came in. Not the critical page: each race was confirmed. | A hot key whose settles land between the edge's read and Python's, or settles slower than usual. Read the message's count of periods as a clue, not proof: two periods can be fifty minutes apart, so check the race lines' timestamps rather than treating a low count as a brief burst, whereas races across many periods point at a persistent cause or defect. Read the race lines (`fastpath edge decide shadow window race:`) for the keys and gaps, and `fastpathwatch edge`'s `window_race_ratio`. Above the gate's 0.05% over its span, `enforce` waits, or goes back to off, until it is explained (`fastpath-edge-decide.md` §6). |
| `edge_funding_race` | The decide shadow's confirmed funding races (`funding_race.*`: Python's credit refusal of rows the shadow's read found covering the hold, while the read Python's 402 names did not) ran past what a race explains: over the last hour, more than 5% of the credit refusals whose rows the shadow read, and at least 5 races. The alert is raised at a period's close only when the hour's figures change (the condition newly holds, or the period just closed added a race), not each minute, and the message names how many of the hour's periods the races came in. Not the critical page: each race was confirmed. | A workspace near the end of its credit whose many concurrent requests settle between Python's read and the shadow's explains a few; past 5% it is the backstop for a defect that passes the race test every time, such as Go's credit read seeing credit Python's does not. Read the message's count of periods as a clue, not proof: two periods can be fifty minutes apart, so check the funding lines' timestamps rather than treating a low count as a single burst (on 2026-12-13, five races in one minute as one workspace's credit ran out under about a thousand requests in one minute raised the alert every minute for an hour before it was changed to fire only on change), whereas races across many periods point at a defect. Read the funding lines (`fastpath edge decide shadow funding: class=funding_race...`): `python_sum` far below `sum` again and again, or `reread_sum` equal to `python_sum` while `sum` stays high, is that defect. Read the rows by key at a line's `python_at` and at its second (`gcloud spanner databases execute-sql ... --read-timestamp=T`, as for `funding=marked` above, and within 24 h of the line, since the version retention is one day) and compare them with the line's figures. |
| `other` | An alert whose message is none of the auditor's or the edge's. | Read the entry's message. |

## Mending a kept settle

A settle that the auditor kept (`settle_quarantined`) and whose authorization
is open and marked is not written by Python, which does not write the settle that a lease says
won for a marked authorization, and nothing says that an auditor will come to
it again: it can stay open until it is mended. A day on which
`settle_quarantined` fired is not a day that counts for a wider mark
(`fastpath-deploy.md`, "Marking settles"). That it did not fire does not say
that none was kept: the kinds' row says when no alert tells of an entry.

This text has no procedure for mending one and no rules for it, and no settle
is written from it. A mend is a change of its own: written for the entry at
hand, from what was read of it, from the design
(`docs/design/fast-admission-terminals.md`, 4.4 and 4.5) and from the code as
it is then, with its tests, and reviewed as any change to the money path is.
No tool writes a settle by hand. Until that change is made nobody changes the
entry or its rows by hand: they are read, each by its key, and written down.

Nor does this text say what the auditor does around an entry by itself. That
is the settle writer's and the pending work's
(`fastpath/internal/store/settlewrite.go`, and `pending.go` and
`settlerows.go` in `fastpath/internal/auditor`), with their tests, and a mend
is written against them as they are at its commit: an account of them here
would be shorter than they are, and wrong somewhere. One thing of it is for
whoever reads the table:

**An entry can change, or go, with no mend**, unless it says
`usage_unbooked`. An auditor can come to an entry again, and what it does
then is the code's: it can leave the entry as it is, give it another reason,
or take it out, and it takes one out for more causes than having written the
settle. One that says `usage_unbooked` it leaves as it is, whatever is booked
later. Nothing here says that an auditor will come to an entry. So an entry
that is gone does not say that its settle is written, and one that is there
does not say that what its reason names is still so. What says how a settle
stands is its rows: the authorization, its reservation and what a settle
writes, each read by its key.

## Retirement overdue

`retire_overdue` (`AlertRetireOverdue` in `fastpath/internal/auditor/alerts.go`,
raised by the auditor's retirement sweep in `fastpath/internal/auditor/retire.go`)
means a lease has already closed and finished its pending packs, so its donors
hold nothing, but an open (`settled = FALSE`) row in `tr_gateway_authorization`
still names the lease past `closed_at + RetireOverdue` (45 minutes by default).
A stream whose gateway stopped is over in the lease two hours after its
admission, but its row is open until the reaper's first pass after the row's
reservation expires, up to half an hour later if the reaper keeps up. That is
no fault, and the allowance outlasts it. If many leases are told of at once,
look first whether the reaper has more expired rows than its passes take.
Until every open row naming the lease settles, the lease stays closed with
`retire_at` NULL, the stager keeps staging records for it, and `fastpathctl
status` reports the workspace not done. The alert is raised once per member for
each continuously kept lease; its `subject` is `<lease_id> kept by open row
<authorization_id>`, naming the lease and one blocking row and never a
workspace.

This alert cannot fire until admission writers write `lease_id` into
`tr_gateway_authorization`. While every row's `lease_id` is NULL, the
null-filtered index `tr_gateway_authorization_by_lease` holds no entries and no
open row can keep a lease from retiring.

What to check:

1. Read the named authorization row by its primary key (`authorization_id` from
   the alert's `subject`) to find its `workspace_id`, `created_at`, `settled`
   state and `reservation_id`. When `reservation_id` is set, read that row of
   `tr_reservation` by its primary key for its `expires_at`: the row becomes
   eligible for reaping only after it. (A leased reservation holds no credit
   or key amount itself.)
2. Check whether that authorization's settle or reap is stuck: inspect the
   control plane's settle and reap logs for the authorization id (including any
   `leased_reap_overdue` or `settled_without_intent` lines, whose kinds are in
   the table below) and confirm the auditor is not lagging on the lease's
   records.
3. Run `/opt/fastpath/fastpathctl -database $DB status WORKSPACE` for the row's
   workspace: it reports `ClosedUnretired`, prints `kept_leases` and a
   `why_not` line naming each lease kept by an open row, and exits 3 until the
   row settles and the retirement sweep sets `retire_at`. It checks for open
   rows only among the first 100 closed leases not yet retired, in lease id
   order, so a kept lease past those 100 is not named until earlier ones
   retire.

## Commit budgets, quarantine and repeated commit failures

`fastpath/internal/store/commit.go`, `fastpath/internal/auditor/deadline.go`,
`fastpath/internal/auditor/runtime.go`, and `fastpath/internal/auditor/tally.go`.
The auditor packs commits within conservative per-pack and whole-transaction
budgets (`store.MaxPackBytes` = 4 MiB for multi-winner packs,
`store.MaxPackCellBytes` = 10 MiB hard single-cell limit,
`store.MaxCommitBytes` = 64 MiB provisional byte budget, 36 MiB below 100 MiB,
and `store.MaxCommitMutations` = 60,000 combined buffered-mutation and DML
writes, 20,000 below 80,000), writes only changed `tr_lease_hold` rows, and
isolates oversized or quarantined leases as solo commits. All four alert kinds
below are notifying `ERROR` policies in `infra/fastpath_alerts.tf` (via
`local.fastpath_alert_kinds`, using `condition_matched_log` like the other
auditor alerts).

### Looking up a workspace from a lease ID

Because `commit_too_large`, `commit_mutation_underestimate`, and
`lease_quarantined` carry a lease ID (never a workspace ID or raw error text;
for `commit_mutation_underestimate`, `lease=` is empty when `committed=0` on a
wholly refused batch) while `fastpathctl -database $DB status WORKSPACE`
requires a workspace ID, resolve a non-empty lease ID first using the indexed
low-priority lookup on `tr_lease_by_id` (matching `findLease` in
`fastpath/internal/store/lease.go`, with
`DB=projects/$PROJECT/instances/$INSTANCE/databases/$DATABASE`):

```bash
gcloud spanner databases execute-sql $DATABASE \
  --instance=$INSTANCE --project=$PROJECT \
  --priority=low --timeout=15s \
  --sql="SELECT workspace_id, state FROM tr_lease@{FORCE_INDEX=tr_lease_by_id} WHERE lease_id = 'LEASE_ID' LIMIT 1"
```

Then inspect the workspace from a node:

```bash
/opt/fastpath/fastpathctl -database $DB status WORKSPACE
```

Note that `fastpathctl -database $DB closed ADDRESS` checks node-level state only
(`fastpath/cmd/fastpathctl/main.go`), not a single lease ID.

### Commit too large (`commit_too_large`)

`AlertCommitTooLarge` fires when a single lease's `WriteBytes` exceeds
`MaxCommitBytes` (64 MiB) or `WriteMutations` exceeds `MaxCommitMutations`
(60,000 combined mutations). A common cause is an indivisible hand-off manifest
whose changed holds are all written in one commit: at 18 mutations per hold
plus the 39-mutation empty-pack base with `DropChunks` (38 without), 3,331
changed holds fit inside 60,000 combined mutations and 3,332 route solo with
this alert. `commitAll` (and `stopAtGap` when oversized on either axis) commits
the lease alone so it cannot fail neighboring leases, and `Store.Commit` still
allows a solo request (`len(reqs) == 1`) through above `MaxCommitBytes` or
`MaxCommitMutations`, provided its winner pack is at most `MaxPackBytes` (4 MiB)
when it contains multiple winners (`len(Winners) > 1`) and at most
`MaxPackCellBytes` (10 MiB) when it contains a single winner.

Check `fastpath auditor:` for `est_bytes_max`, `est_mut_max`, `actual_mut_max`,
`shape_manifest_100`, `failures`, `failure_classes`, `pending_count`, and
`oldest_delivery_age_ms`. The alert is suppressed per lease across retries until
a later commit on that lease succeeds, the lease finishes, or the process
restarts.

### Mutation underestimate (`commit_mutation_underestimate`)

`AlertCommitMutationUnderestimate` fires when a successful `Store.Commit`
callback returns populated `CommitStats` with `ActualMutations > EstMutations`
(summed over committed `Refused == ""` leases only). The subject is
`lease=<id> committed=<n> estimated=<e> actual=<a>`, where `<id>` is the first
committed lease ID and is empty when the batch is wholly refused (`committed=0`).
Note that on a batch where
another sibling was malformed, this alert still fires if a valid stat reported
an underestimate, while the summary line records `malformed` and leaves
`underestimates=0`.

Keep five limits of commit statistics in mind when investigating:

1. A rejected commit returns an error without successful `CommitStats` (counted
   under `failures` and `failure_classes`).
2. A sufficiently large underestimate can cross Spanner's 80,000 limit on its
   first occurrence and fail before alerting.
3. Conservative overestimates on other committed leases in a multi-lease batch
   can mask an underestimated component on one lease.
4. A missing callback or nil `CommitStats` produces no alert; those are tracked
   separately by `stats_missing_callbacks` and `stats_nil`.
5. `CommitStats.MutationCount` counts mutations only, not transaction bytes
   against 100 MiB (`SPANNER_SYS.TXN_STATS_TOP_10MINUTE.avg_bytes` is a bucket
   average, not a per-transaction maximum).

### Leaving quarantine (`lease_quarantined`)

Quarantine is kept only in memory on the auditor member (not persisted in
Spanner) and survives `dropLease` reloads so a failing lease continues to commit
solo without re-alerting across retries.

- **Ordinary request-local or allow-listed codes (`local`, `InvalidArgument`,
  `FailedPrecondition`, `OutOfRange`):** `local` is an explicit
  `store.LocalError` (the store's own request-local or lease-local errors, such
  as `readLeaseMoney` seeing an out-of-range donor shard, invalid commit state
  or money, or overflow). The three gRPC codes are a heuristic operational
  allow-list, not proof of single-request provenance (for example,
  `FailedPrecondition` can follow an incomplete read stream or a forgotten
  re-sent commit, and an underlying shared-credit RPC returning one of those
  codes follows the same rule). Resolve the workspace via `tr_lease_by_id`,
  inspect `fastpathctl -database $DB status WORKSPACE` and the node's logs, and repair the
  underlying cause. Ordinary quarantine clears automatically on the next
  successful solo commit for that lease (or when the lease finishes: closed,
  stopped at a gap, or `ErrNoLease`).
- **Oversized single winner (`code=pack_cell_limit`, `cellBlocked`):** raised
  before any member mutation when a single winner's encoded pack
  (`20 + len(w)`) exceeds `store.MaxPackCellBytes` (10 MiB) on either the owner
  (`Apply`) or drain (`ApplyRow`) path. Any valid prefix is committed solo (on
  the drain path, the prefix's winners are stored, eligible pending ticks up to
  `h.applied` are acknowledged, and later ticks skip `ReadDrainSince`). If an
  already-quarantined lease later hits `ErrWinnerTooLarge`, it emits one
  `lease_quarantined` alert with `code=pack_cell_limit`. Once the valid prefix
  lands or is empty, `cellBlocked` has **no in-process recovery event**. To
  clear it:
  1. Resolve `workspace_id` via `tr_lease_by_id` and run
     `fastpathctl -database $DB status WORKSPACE`.
  2. Repair the underlying cause, or disable/close the affected lease or
     workspace (`fastpath-turn-off.md`).
  3. Gracefully restart `fastpath` on the hosting node (`fastpath-deploy.md`,
     "Taking a pinned release"):
     - Mark it leaving with `SIGUSR1`: `sudo systemctl kill -s USR1 fastpath`.
     - Wait until `/opt/fastpath/fastpathctl -database $DB node ADDRESS` exits
       0 (if the node serves the edge, also wait for the backend to report
       `UNHEALTHY` plus 24 s before stopping, per `fastpath-deploy.md`).
     - Restart the unit to discard the in-memory quarantine map and release
       retained deliveries for redelivery: `sudo systemctl restart fastpath`.
     - Confirm from the other node that `fastpathctl -database $DB node ADDRESS`
       reports `"State": "serving"` and `"Live": true`, and
       `curl -sS -o /dev/null -w '%{http_code}\n' http://ADDRESS/owner/ping`
       returns `204`.
  4. Confirm `pending_count` and `oldest_delivery_age_ms` clear on
     `fastpath auditor:` and that no new `lease_quarantined` alert fires.

### Repeated commit failures (`commit_failures_repeated`)

`AlertCommitFailuresRepeated` fires outside `tallyMu` on the
`auditor.SustainedCommitFailurePeriods` (3rd) and each subsequent consecutive
active aligned 1-minute `TakeTally` period (`period_s=60`) that records
`nonLocalFailures > 0` (including mixed periods that also had a success, and
including `malformed > 0` while the context is live). Quiet periods
(`attempts=0`) leave the streak unchanged; a period with `successes > 0` and no
non-local failure resets it; shutdown flushes (`FlushTally`) do not advance it.

Read `classes` in the alert subject (`periods=<n> classes=<Class:count,...>`)
and `failure_classes` on `fastpath auditor:` lines rather than
relying solely on `auditor: spanner commit failed:`, which shares a 30 s per-key
rate limiter and can hide a later error class behind an earlier one. Note:

- `DeadlineExceeded` is non-local: it does **not** fan out to solo commits or
  shrink batches. A slow sorted batch is dropped and deterministically
  reassembled until latency clears or an operator intervenes.
  `auditor.StoreDeadline` is a 15 s child-context deadline, and on a
  transaction-body failure the client runs a background `Rollback` RPC with its
  own 30 s timeout, so a failed attempt can run up to about 45 s before the
  watchdog (`CommitStall` = 60 s) fires.
- Non-local store-authored errors (such as `ErrCreditRowsIncomplete`,
  `ErrCreditRowsChanged`, bare `errTooManyCreditShards` from `readCreditRows`,
  and `writeLeaseCommit` `rows != 1` or `n != 1`), unrecognized statusless errors
  (including nil `GRPCStatus()`), context errors, and all gRPC codes outside the
  three-code heuristic allow-list drop the batch without fanout or quarantine.
  A persistent shared-workspace defect can therefore repeatedly drop a sorted
  multi-lease batch containing leases from unrelated workspaces until cleared.
- `malformed` means `acceptCommitResults` rejected a commit result (wrong
  cardinality, zero commit timestamp, mismatched `Ref`, unrecognized refusal or
  a refusal carrying non-zero/non-empty fields, invalid state including `"open"`
  when the lease must be draining, unexpected `NewVersion`, or a `Committed`
  error). Wrong cardinality or a zero commit timestamp drops the entire batch
  without acknowledging any deliveries. Otherwise, each entry is validated
  independently: a malformed individual result drops only that lease without
  acknowledging its deliveries, while valid siblings in the same batch still
  commit and acknowledge (and recognized clean refusals drop only those refused
  leases). In all cases there is no solo fanout and no quarantine, and the
  attempt counts as one failure with class `malformed`.

## The fleet audit

`docs/design/fast-admission-widening.md` §7, `fastpath/internal/auditor/fleet.go`.
A node started with `-fleet-audit` (the instance attribute
`fastpath-fleet-audit` `true`) runs it while it owns the ring key
`fleet-audit`: of the live, serving members that take leases, the one
rendezvous hashing picks for that key, as for a workspace shard. So it runs
on one node, moves when that node leaves or is replaced, and a new owner
begins within a minute. Each pass, an hour apart, reads the workspaces
`tr_fastpath_workspace` names enabled or changed within 26 hours (never by
reading leases), and audits them at most five a second, each in a 10 s
deadline but for its leases' winners (below), at low priority, with no retry
within the pass: those with a lease
open or draining first, then those whose switch changed, then the rest, the
least recently tried first, so a workspace whose checks keep failing takes
its turn rather than going first in every pass. Each workspace gets `fastpathctl audit`'s
checks but one (`CheckHolds`, of its leases' open holds, which only the command
makes), each in read-only transactions by the workspace's keys:
`CheckIdentity` (the synchronous holds counted beside the leases'),
`CheckBookedUsage`, `AuditSums` and the winners check. There is no `-funded`:
the counter reconciler's combined identity covers the credit rows.

The winners check holds each lease's row to its packs, which are kept with the
lease for seven days after it is retired, so what there is to read grows with what
the workspace settles in a week. `fastpathctl audit` reads it all. The fleet
audit reads the leases twenty at a time, each read in 10 s of its own, those
not closed first, and a closed lease once: nothing is booked on it again. The
owner remembers which closed leases it has checked, and reads one again when
its row's version or what it booked has changed, or when the read it was part
of found a problem, so a fault is told at every pass while it lasts. A pass
that could not read all of a workspace's leases counts it in `failed`, and the
next goes on from there. When the key moves between two reads, the pass ends
there: the workspace is in neither `audited` nor `failed`, and the new owner
begins with every lease.

Each pass writes one line in the journal as it begins, one at least every
30 minutes as it goes (its counts so far, `ended=false`), and one as it
ends, its summary (`ended=true`), whatever it found:

```
fastpath fleet audit: due=3 audited=3 leased_due=2 leased_audited=2 faults=0 failed=0 stale=0 complete=true took_ms=812 ended=true
```

A pass may run its whole hour, so two summaries can be two hours apart;
the lines the absence policy counts, all three kinds, are never more than an
hour and a minute apart while the audit runs. Read passes from the
`ended=true` lines alone.

`due` and `audited` count every workspace due and those whose checks all
ran; `leased_*` the same for those with a lease; `failed` the workspaces
whose checks did not all run; `complete` whether every workspace due was
audited. A pass stops when its hour is up or the key moves, and says so
here. A failed check is logged by its class alone, at most once every 30 s
a check (`auditor: fleet audit: the identity check of a workspace failed:
DeadlineExceeded`), as the auditor's other lines are. What the owner
remembers (each workspace's last try and last audit, when it first saw it
leased, since when its checks fail, and the closed leases it has checked) is
its own: a new owner counts a workspace's three hours from its first pass,
and that pass reads the winners of every lease still there.

```bash
gcloud logging read 'logName="projects/quill-cloud-proxy/logs/fastpath_journal" AND jsonPayload.MESSAGE:"fastpath fleet audit: due="' \
  --project=quill-cloud-proxy --freshness=6h --limit=20 \
  --format='table(timestamp,labels."compute.googleapis.com/resource_name",jsonPayload.MESSAGE)'
```

For **TR Fast path: fleet_audit_stale, no summary**: find which node should
own the key (the summaries' last node, or the live serving members), then on
it read `sudo journalctl -u fastpath --since '-3h' | grep 'fleet audit'`. No
line at all is a node started without `-fleet-audit` (check its unit's
arguments) or one whose start failed; a repeated `reading the workspaces due
failed` is Spanner from that node. Meanwhile run `fastpathctl audit` by hand
on each workspace with a lease (`fastpathctl status` shows its leases).

## The record comparer

Whichever node owns the ring key `record-compare` reads the settles whose work
was done in each ten minutes (UTC), ten minutes after they end, and compares
their full records with Python's rows
(`docs/design/fast-admission-terminals.md` section 8, step 7). It writes
nothing but its lines and its alerts, so a fault in it charges nobody. Each
window has one line, whether it finished or not and if nothing settled in it:

```bash
gcloud logging read 'logName="projects/quill-cloud-proxy/logs/fastpath_journal" AND jsonPayload.MESSAGE:"fastpath record compare: window_start="' \
  --project=quill-cloud-proxy --freshness=3h --limit=20 \
  --format='table(timestamp,labels."compute.googleapis.com/resource_name",jsonPayload.MESSAGE)'
```

`complete=false` is a window that stopped early. One whose read failed (the
node's `auditor: record compare:` lines give the error's class) is read again
a minute later, three times at most, and after the third the next window is
read: that one is missed, within minutes and with lines still coming, so no
policy pages. Its three `complete=false` lines, and none with `complete=true`,
are what shows it. One whose node lost the key is read by
the node that has it now. One that was still being read when it fell an hour
behind is not read again. The step 7 gate needs every window of its day to
have a line with `complete=true`.

`short` counts the settles whose record has nothing to compare, and `short_load`
those of them that are the load generator's. The rest are Python's, and none is
expected once every service has `TR_FASTPATH_FULL_RECORD` on: one is either from
a revision that has it off ([fastpath-deploy.md](fastpath-deploy.md), "Turning
the full record on", lists them), or of a record over 2 MiB, or of one that could
not be made, which is a fault in the service. The service that sent either names
it, by the id of its authorization (`too large, sent short`, `not made, sent
short`). The customer is charged the same:

```bash
gcloud logging read 'resource.type="cloud_run_revision" AND "fastpath full record" AND "sent short"' \
  --project=quill-cloud-proxy --freshness=1d --limit=20 \
  --format='value(timestamp,resource.labels.service_name,resource.labels.location,textPayload,jsonPayload.message)'
```

The comparer names each of Python's, and no more than 20 in a window, by its
lease's id and by that one:

```bash
gcloud logging read 'logName="projects/quill-cloud-proxy/logs/fastpath_journal" AND jsonPayload.MESSAGE:"fastpath record compare short:"' \
  --project=quill-cloud-proxy --freshness=1d --limit=100 --format='value(timestamp,jsonPayload.MESSAGE)'
```

For **TR Fast path: record comparer, no window read**: find which node should
own the key (the last lines' node, or the live serving members), then on it
read `sudo journalctl -u fastpath --since '-2h' | grep 'record compare'`. No
line at all is a node that runs a release from before the comparer, was
started with `-compare-records=false` (check its unit's arguments), or has not
read the members for a minute (its other lines say so). Lines that stop after
windows of very many settles are a comparer too slow for them: at most 200
packs and settles are read a second (`Compare.Rate` in `service.Defaults()`),
and a window has its line only once all of it is read.
A node that takes the
key reads the hour before, so if the comparer was keeping up, a silence misses
windows only once no node has compared for longer than that. One that was
behind has less: what it had not read of the time before that hour is missed at
once. The lines show it, as each window that was read has one. After a missed
window, as after one that three failed reads missed, the gate's day begins
again. The policy sees a silence only after
a line it has counted: one that never began is for the pin's own check
([fastpath-deploy.md](fastpath-deploy.md), "Turning the record comparer on").

## Edge settle differences (`settle_differs`)

`infra/fastpath_alerts.tf` defines the log-based metric
`logging.googleapis.com/user/fastpath_settle_differs` and the alerting policy
**TR Fast path: settle_differs**, matching every `fastpath.settle_differs` line
written by `fastpath.service` at `ERROR` or above (`fastpath/internal/edge/settle_compare.go`
`logDiff`, emitted through `writeError` in `fastpath/internal/service/service.go`).
Find the lines with:

```bash
gcloud logging read 'logName="projects/quill-cloud-proxy/logs/fastpath_journal" AND labels.unit="fastpath.service" AND severity>=ERROR AND jsonPayload.MESSAGE=~"^fastpath[.]settle_(differs|record_members) "' \
  --project=quill-cloud-proxy --freshness=2h --limit=100 \
  --format='table(timestamp,labels."compute.googleapis.com/resource_name",jsonPayload.MESSAGE)'
```

Each `fastpath.settle_differs` line carries
`authorization_id=<id> what=<kind> python=<status> members=<fields>`,
where `what` is `answer`, `charge`, `refused`, `winner`, or `record`. For
`record` the members follow in a line of their own,
`fastpath.settle_record_members`, once the other record is read, within five
minutes, with only `authorization_id` and `members`. `members=unread` there means
that it was not read in that time or before the node was shut down, or that too
many waited to be; a node that is killed first writes no such line. A release from
before that line (a9ddb48ee is one) writes the difference only after it has
looked for the other record, with the members in it.

Any difference, in step 10, 11, 15 or 17, blocks the next size and restarts the
hold (`docs/design/fast-admission-terminals.md` section 8.1). In step 11 that
is one of the reference hundredth or one of a workspace that the edge does not
answer yet, which is compared all the same. From step 17's first size on it can
be a request that does not stream, and from step 15's one of `/v1/messages`.

Read the named authorization row and its lease record by primary key at low
priority. The row's `stage_d_reason` says which it is: `ok` for a stream,
`leased_not_streaming` for a request that does not stream, and `leased_messages` for
one of `/v1/messages`, whether it streams or not. The settle itself was Python's, since the edge compares none that it answers. But the edge may answer
others of the same kind with the same fault. So stop those answers first, at once
while a size is counted, and otherwise if the cause is not cleared at once
(`fastpath-deploy.md`):

- **A stream**, whoever answered it: "To stop" in "Answering settles", whenever the
  edge answers any stream's settle, with `TR_FASTPATH_EDGE_SETTLE_WORKSPACES` cleared
  too. It is one whole change: with `TR_FASTPATH_EDGE_SETTLE_PERCENT=0` alone a router
  does not start while the answers of a later step are on.
- **A request that does not stream**: the table at "To stop" in "Requests that do
  not stream" has the stop for each fault. For one in the marks or in what reads
  them that is the full one, which sets `TR_FASTPATH_NOT_STREAMING_PERCENT` to `0`.
  The stop of a stream leaves that share as it is, and customers go on getting
  the marks.
- **A `/v1/messages` request**: "Stopping and release floors" in "Claude-style
  requests (/v1/messages)", which sets `TR_FASTPATH_EDGE_SETTLE_MESSAGES` to `false`
  and, for a fault in the marks or in what reads them, its share to `0`.

Then add the cause to the synthetic match corpus before restarting the hold.

## Edge heartbeat differences (`heartbeat_differs`)

**TR Fast path: heartbeat_differs** matches every `fastpath.heartbeat_differs`
line written by `fastpath.service` at `ERROR` or above, and every minute line
with `differs` among its `ends` or any entry in its `diffs`. Each difference line names the authorization,
what differed and the edge's answer beside Python's, or beside the front door's.
The line's fields, the counts beside it and the command
that finds them are in the section on the edge's heartbeat lines below
(`fastpath edge heartbeats`).

The line and the counts are written apart, the line possibly later, and a node
can drop a line that waits. So a minute that counts a difference has one, with
or without a line for it; its `diffs` say of what kind.

Any difference blocks the next size and restarts the hold
(`docs/design/fast-admission-terminals.md` section 8.1). While the edge only
compares, it never gives the caller its own answer. So find out first which of
the two was wrong: Python's comes before the rest. `what=answer_body` is an
answer of Python's that the edge could not read. `what=owner_answer` compares
with the front door's answer and not with Python's: its `python_status=0` is no
failure of Python's. Then find the cause, add it to the corpus, and only then go on.
From step 14 on the edge answers, and a difference is of the hundredth that it
leaves to Python, of a workspace that it does not answer yet, or of an owner's
answer: stop its answers first (`fastpath-deploy.md`, "Answering heartbeats", "To
stop").

## Nothing compared

**TR Fast path: no settle compared**, **no heartbeat compared**, **settles
answered and none compared**, or **heartbeats answered and none compared**. The
edge counts a settle or a heartbeat that it compared as `same` or `differs`
among the `ends` of its minute line, and one that it answered itself as
`answered` among `ends`. The first pair pages when for about twelve hours
Monitoring has had no point of a compared line from any node of the regions
that the balancer sends to (`local.fastpath_edge_regions`). The second pair
pages per region when over the last twelve hours a region answered more than
2,000 settles, or 20,000 heartbeats, and compared none; its incident carries the `region` label. Read the
lines of the route that the mail names (`heartbeats` in the place of `settles`
for a heartbeat), one a minute from each node. With two regions behind the
balancer, change the zone filter below to take both
(`(resource.labels.zone:"us-central1-" OR resource.labels.zone:"us-east4-")`),
or to the region named in an answered-and-none-compared alert. First the last ten
minutes:

```bash
gcloud logging read 'logName="projects/quill-cloud-proxy/logs/fastpath_journal" AND resource.labels.zone:"us-central1-" AND labels.unit="fastpath.service" AND jsonPayload.MESSAGE=~"^([0-9/]+ [0-9:.]+ )?fastpath edge settles: "' \
  --project=quill-cloud-proxy --freshness=10m \
  --format='table(timestamp,labels."compute.googleapis.com/resource_name",jsonPayload.MESSAGE)'
```

Then the last minute in which the edge compared one:

```bash
gcloud logging read 'logName="projects/quill-cloud-proxy/logs/fastpath_journal" AND resource.labels.zone:"us-central1-" AND labels.unit="fastpath.service" AND jsonPayload.MESSAGE=~"^([0-9/]+ [0-9:.]+ )?fastpath edge settles: .* ends=[{][^}]*\"(same|differs)\":[1-9]"' \
  --project=quill-cloud-proxy --freshness=3d --limit=1 \
  --format='table(timestamp,labels."compute.googleapis.com/resource_name",jsonPayload.MESSAGE)'
```

For the lines around that time, run the first command with
`AND timestamp>="FROM" AND timestamp<"TO"` at the end of its filter and without
its `--freshness`.

- Lines with `same` or `differs` among their `ends`: the edge compared one in
  that minute. See whether the metric has a point for it.
- Lines with `answered` among their `ends` and no `same` or `differs` (the
  answered-and-none-compared alert): the edge is answering without holding back
  its reference hundredth, or the comparison fails before it counts `same` or
  `differs`. Check `ends`, `reasons`, and the edge policy on that region's
  nodes. A heartbeat is held back by its stream, so a few hundred very long
  streams can go by with none held back. `held_back` in the region's lines
  `fastpath edge heartbeats total:` has what became of those that were, since the
  process began. If it grew over these hours, some were held back and not one was
  compared: that is a fault. If it did not grow, take it for a fault too, unless
  the streams that were open in the region in these hours are counted and were no
  more than a few hundred. Settles do not count them: a stream can be open still,
  or end without one.
- No line at all: see whether the nodes run (`fastpath-p1.md`), then the journal
  on a node.
- Lines with `arrived=0`: the edge took none in to compare. See a settle line's
  `wires`, the route's weight in the live URL map and the backend's health.
- Lines that arrive and end otherwise: their `ends` and `reasons` say why
  (`fastpath/internal/edge/settle.go`, `heartbeat.go`). Where the edge answers
  for a workspace itself, it compares a hundredth of that workspace's and the
  rest end `answered`.

No gate and no size is read as met over a time in which nothing was compared.

## The second region's cell check

**TR Fast path: second region cell check silent**. Each node of `us-east4` runs
`loadgen -check` every minute (`fastpath-check.timer` and
`fastpath-check.service`, `docs/design/fast-admission-regions.md` section 6)
against its own front door and its own edge, using the internal test workspace
(`8b682b96-d8ef-4631-b0ee-bbf41816f1f8`, `fastpath-synthetic`). Each run prints
one line to stdout: `fastpath cell check: ok=true took_ms=N` or
`fastpath cell check: ok=false took_ms=N what=JSON`. This policy pages when
Monitoring has had no `ok=true` line from any node of `us-east4` for fifteen
minutes (a single bad minute does not page).

**Customers depend on `us-east4` as soon as `TR_FASTPATH_CELLS` names it**, since
routers then ask its front doors, **or a balancer leads there**
(`local.fastpath_edge_regions`). While either is so, look at `fastpath.service` and
the backend's health right away as well. When neither is so, no customer's request
reaches those nodes.

First, read the last `ok=false` lines from `us-east4`:

```bash
gcloud logging read 'logName="projects/quill-cloud-proxy/logs/fastpath_journal" AND resource.labels.zone:"us-east4-" AND labels.unit="fastpath-check.service" AND jsonPayload.MESSAGE=~"^fastpath cell check: ok=false "' \
  --project=quill-cloud-proxy --freshness=1h --limit=20 \
  --format='table(timestamp,labels."compute.googleapis.com/resource_name",jsonPayload.MESSAGE)'
```

Read `what` on the failing lines (words and counts only, never an envelope, an
id or a reply body). Each of the three parts points to a different layer:

- `stream` (`"ok":false`): the streaming authorize (with open heartbeat
  declared), two heartbeats a second apart, which ask as the edge's do for the
  hold that the owner recorded, and settle on the node's own front door (`-front`).
  - `authorize_failed` with `authorized="off"`: a node's copy of the switches has
    the workspace off. It is this node's, or that of the node that owns the
    workspace's shard: read the journal of each node of the region. Either the
    workspace is off
    (`fastpathctl -database $DB status 8b682b96-d8ef-4631-b0ee-bbf41816f1f8`), or the
    copy is too old to go by, which every workspace then has. To turn it on again:
    "The second region's check" in `docs/runbooks/fastpath-deploy.md`.
  - `authorize_failed` with `authorized="busy"`: the shard's owner has no lease
    with room, gets no grant, or cannot be reached from this node; the workspace
    lacks credit; or the front door has withdrawn. One such line at the hour that the
    workspace's lease ends, or as a node joins or leaves, is normal.
  - `authorize_failed` with `authorized="failed"`: the owner could not seal the
    envelope, or what it sealed did not pass this node's look at it. The second is
    counted as `failed_admit_envelope` in the node's lines `fastpath front door:`, and
    the first is not in the journal. A node that cannot read its envelope key does not start. Where the
    owner is another node, its key may be one that this node does not take
    (`docs/runbooks/fastpath-key-rotation.md`).
  - `authorize_failed` with `authorized="error"`: the node's front door did not
    answer in time, or not with a 200 and a reply that can be read, or it admitted
    without an envelope, a lease or an end of life to come.
  - `heartbeat_failed` (`streamed="refused"` or `"stopped"`): the owner rejected
    a heartbeat, could not be reached, or accepted one without a deadline to come
    or without the hold as the heartbeat gave it; or the front door did not take the
    row: the admission, the lease or the end of life that the authorize answered is
    not the envelope's.
  - `terminal_failed`, `wrong_winner`, or `wrong_charge`: the settle failed to
    publish to `us-east4`'s settle log or record topic (check whether the node
    withdrew from Pub/Sub), the owner or peer failed, the hold was already
    decided otherwise, or the answer had another record's digest.
- `refund` (`"ok":false`): the non-streaming authorize and refund on `-front`.
  `authorize_failed` points to front door, owner or Spanner admission as above;
  `terminal="invalid"` means a row that the front door did not take (as for a
  heartbeat), or a hold that its owner does not know;
  `terminal_failed`, `wrong_winner`, or `wrong_charge` points to the owner, peer
  link or `us-east4`'s settle log publish path on a refund.
- `edge` (`"ok":false`): `GET {edge}/health`, which the node's edge proxies to
  `us-east4`'s Cloud Run router without signing a gateway request.
  - `unreachable` or `timeout`: the node's edge listener (`fastpath.service` on
    port `8081`) is down or hung, or `us-east4`'s Cloud Run upstream is not
    reachable over `us-east4`'s NAT or VPC path.
  - `bad_status` (such as `"status":502` or `503`), `redirect`, `bad_json` or
    `bad_body`: the edge reached an unhealthy `us-east4` router, a wrong
    `fastpath-edge-upstream`, or an unexpected reply instead of `200` with
    `{"status":"ok"}`.
- `timeout` or `cancelled` across one or more parts: a call hung past the check's
  45 s deadline, so later parts did not run.

If the query returns no `ok=false` lines, check when the last `ok=true` line
landed (replace `ok=false ` with `ok=true ` in the filter above). No line of
either kind points to the timer, the unit, or log shipping rather than the cell:
SSH to a `us-east4` node and check `systemctl status fastpath-check.timer
fastpath-check.service`, `journalctl -u fastpath-check.service -n 50` (including
a 60 s `TimeoutStartSec` kill before stdout was written), that
`/opt/fastpath/loadgen` exists in the installed release, and that the Ops Agent
is shipping `fastpath_journal`.

## The control plane's lines

Three policies page on lines the control plane writes for requests on the lease
(`infra/fastpath_control_plane_alerts.tf`; `docs/design/fast-admission-streams.md`
§4.4 and §6.4), each also counted by a log-based metric of the same name
(`logging.googleapis.com/user/fastpath_control_plane_<kind>`). Find the
lines with `gcloud logging read 'resource.type="cloud_run_revision" AND
textPayload:"ERROR trusted_router.fastpath fastpath.<event> "'`.

| Kind | What happened | What to do |
|---|---|---|
| `heartbeat_divergence` | An owner refused a leased stream's heartbeat the control plane's transaction had accepted (`status=rejected`), a front door could not open its envelope (`status=invalid`), or in heartbeat-rule comparison (step 9 or step 12's hundredth reference) the owner's verdict or accepted snapshot disagreed with the row's (`fastpath.heartbeat_rules_differ`). The same metric and alert policy match both `fastpath.heartbeat_divergence` and `fastpath.heartbeat_rules_differ`. On `heartbeat_divergence`, the enclave was told `out_of_cohort` and stopped the stream, which settles what it delivered. On a second-marked stream (`lease_mark = 'settle,hb'`, step 12), Python skips the row's transaction and the owner enforces `stale_seq`, `endpoint_mismatch`, and `usage_regression` directly, so a `rejected` answer carrying one of those rules is an expected refusal and does not log this line; `invalid`, or `rejected` with no hold rule, still does. | Gate P (§8.3) and step 12's reference (§8.1) need none. Read the authorization's heartbeat lines and the owner's records: a `rejected` on a row-checked stream or a `fastpath.heartbeat_rules_differ` line means the two validations or snapshots disagree, a defect to fix before streams move on (and blocks or restarts step 12's size); an `invalid` means the envelope's key is no longer accepted (`fastpath-key-rotation.md`: the old key must stay accepted for a hold's life). A marked row's `invalid` can also mean that its envelope is not its own (see `fastpath marked row's envelope is not its own` in its settle's lines): its settles are not taken either, and the row is to be read by a person. Set `fastpath_pilot_streams` off (or empty `TR_FASTPATH_HEARTBEAT_MARK_WORKSPACES` and set `TR_FASTPATH_HEARTBEAT_MARK_PERCENT="0"` when the fault is confined to second-marked streams) until it is explained. |
| `settled_without_intent` | The background leased pass found a leased row expired (a stream or not, our own monitor's included), and the lease answered that a settle won, but no intent, a settle's or a refund's, was left pending or dead to write the settle's records: the charge is booked, its generation record is missing. The row is left, its expiry pushed out, so the line repeats whenever a later pass reaches the row again. | Find the settle in the lease's records (`tr_lease_record` for the authorization, or the record topic's export) and the settle route's lines for it. Write the records by hand only once the cause is known; money is not at risk, the record is. |
| `leased_reap_overdue` | The background leased pass found a leased row expired, and the lease still gave no disposition it can record (pending, a failed, malformed or unserved read, no front door, an envelope the front door refused (`status=invalid`), or a settled answer it cannot record (`status=settled`): an outcome this router does not know, a reap with no `SnapshotSeq` from an older front door, or a sequence above 0 with no snapshot) though the hold's end of life plus 2 hours 40 minutes has passed (every leased row uses this single allowance because `started_at` is the control plane's own commit and does not show whether the lease ever learned of the hold, and an owner that stopped without listing its holds leaves the auditor to close its lease only past a hold's maximum life plus grace). The row is left, its expiry pushed out, so the line repeats whenever a later pass reaches the row again. | Read the lease's state and drain (`drain_overdue` and `pending_work_overdue` on the same lease) and the reconcile's lines for the authorization. `fastpath leased reap disposition unanswered` clears once it answers for connection failures only; with `why=/v1/disposition: malformed answer` it is a contradictory answer and does not clear by itself: compare the front door's release with the router's. `fastpath leased reap envelope refused` waits on the key. `fastpath leased reap disposition not recordable` with `outcome=reaped_snapshot` is an answer with no `SnapshotSeq` and clears once every front door answers one; any other outcome, or `fastpath leased reap without a snapshot` (sequence above 0), does not clear by waiting and needs the lease's records read and the row recorded by hand once the cause is known. Money is not at risk: Python books nothing for the row. |

## The settle follow-ups' lines

A marked settle's refill check, budget emails and milestones are made after it
by a drain in every control process (`services/settle_followup_drain.py`;
`fastpath-deploy.md`, "Marking settles"). It raises two alerts. Each is meant
as a Sentry issue and an `ERROR` line of the router's, once an hour for all the
processes together, and neither is sure: a process that cannot ask whether
another has raised it raises it all the same, so there can be more, and one
that stopped once it had taken the hour for its own leaves the hour without the
line or the issue (`src/trusted_router/synthetic/alerts.py`). Find the lines
with `gcloud logging read 'resource.type="cloud_run_revision" AND
textPayload:"ALERT settle follow-up"'`. That search also gives lines that are
no alert: an attempt that did not raise it, whether another process had the
hour or the same pass had asked already, writes `INFO
trusted_router.synthetic.alerts alert already emitted by a peer:` and then the
alert's words.

| Line | What happened | What to do |
|---|---|---|
| `ALERT settle follow-ups late overdue_seconds=N` | Of the rows that one look of a process's returned, before it claimed any, one has been due for ten minutes or more, and `N` is the most among them. A look returns fifty rows at most, in the order of when each could last be taken: the latest of when it fell due, when a claim on it ran out, and when this process last failed to claim it. So a row whose claim has just run out, or that this process has just failed to claim, can have been due for longer than `N`. No process drains, each one's claims fail, a check goes on failing after its claim, or more rows are due than the processes get through. Refill checks, budget emails and milestones of marked settles wait meanwhile; no settle does. | The fleet page's `scheduler:settle-followups` says when a pass that ended well was last written down, as the start of the five minutes in which it was written down, which can be the five minutes after the ones that it ended in; a pass that a failure of the store's ended writes none (`fastpath-deploy.md`, "Marking settles", step 3). With no beat in ten minutes, read the routers' errors for the drain's own (`settle follow-up`), and Spanner's health. Rows wait and are made when it runs again: nothing is lost, and nothing is to be written by hand. |
| `ALERT settle follow-up held row_pending_seconds=N workspace_id=W window=... reason=R` | One row's check failed, and `N` is half an hour or more: the time from when the row began to wait, as this worker claimed it, to when the worker looked, which is after it made the row's checks. `R` is what the check answered, or the class of what it raised. The row need not have waited, or failed, for all that time: another process can have finished it once this worker's claim ran out, and a row that waited to be tried counts from when it began to wait. While the row has a `due_at` it is not given up: a check is made again of what the row asks then, which a later settle's asking can have replaced. The alert does not say that the row was written as put off, though its own line says that the check is put off again: it is raised too where that write itself raised, and the process cannot tell whether it was made, or whether another process has finished the row since. | `R` says which of two it is. The name of an error's class (`milestone:` before it for a milestone's) is something that a check raised: the line `settle follow-up failed workspace_id=W`, of the same process, has the error whole. Anything else is what the refill's check answered without raising, and no such line was written. An answer is of that one call: it says neither how the refill stands now nor whether a payment was made or its credit booked. What each answer is, and every way to it, is the refill's code (`src/trusted_router/services/auto_refill.py` and `src/trusted_router/refill_claim.py`, with their tests); a payment that is not resolved is for `auto-refill-reconciliation.md`. A row is owed a check while its `due_at` is set, and not for being there: a workspace's row stays for good, with no `due_at` once nothing is owed (`fastpath/schema/fastpath.sql`). |

## The enabler's lines

Two policies page on lines the enabler's job writes
(`infra/fastpath_enabler_alerts.tf`; `docs/design/fast-admission-widening.md`
§4(a) and §5.3), each also counted by a log-based metric
(`logging.googleapis.com/user/fastpath_enabler_<kind>`). With the job's mode
`off` neither can fire; `scripts/deploy/fastpath_enabler_job.sh` pins it to
`apply` since WS2, so both are live. Find the
run with `gcloud logging read 'resource.type="cloud_run_job" AND
resource.labels.job_name="trusted-router-fastpath-enabler"'`: its
`fastpath_enabler.report` line has the counts, and its `fastpath_enabler.list`
lines the workspaces.

| Kind | What happened | What to do |
|---|---|---|
| `mass_disable` | A run would have turned off more workspaces, those let go before whose leases it would revoke among them, for a change of facts (tier below 3, balance under the disable balance, incomplete credit rows, credit rows that break the debt rules, a federated home, a deletion, a probe, a bypass) than its cap, the larger of 20 and a tenth of the enabled set, so it turned none of them off and revoked none of their leases. Latches, pauses, debt and holds were still turned off, and the grant refuses those at once anyway. | Read the report's `would_disable`, which counts each by the first of its causes alone; the `disable` list leaves them out. A workspace that is off already is asked for the higher enable balance, so one let go before can be counted under `balance` with more than the disable balance left, and a deletion beside it goes unnamed. A sudden mass change of facts is more likely a reading defect (the tier job, the snapshot, a setting) than a fact: find it before anything else. To keep the enabler from acting meanwhile, `fastpathctl enabler pause`. If the facts are real, lower the set in steps (exclude list, `disable`) rather than raising the cap. |
| `trust_stale` | More than half of a run's eligible workspaces had a `trust_reconciled_through` older than `TR_TRUST_RECONCILE_MAX_AGE_SECONDS` or none. Their new enables are frozen; nothing already on is turned off for it. | Check the trust reconciler and the tier job (their runs, their `trust.*` lines). Leases are unaffected: the grant reads latches at once. The freeze lifts by itself at the first run after the reconciler catches up. |

## The edge's counts

The edge logs its decide path's counts each minute, and its decide shadow's,
as INFO lines of the same journal (`fastpath edge decide: ...` and
`fastpath edge decide shadow: ...`), each a count of that minute alone. The
decide path's line counts its answers, its `unavailable` answers by the
insert's gRPC code (`unavailable_by_code`), its passes by reason and its
slow passes, and its window checks (`windows`: reads made, `unread`, latency
buckets, verdicts); the shadow's line adds its own `windows`, with how
Python's `RateLimit-*` headers compared (`window.agree`,
`window.differ.*`, `window.same_inputs.*`); the alerts above are raised from the same minute's counts.
`fastpathwatch edge` sums a span's lines (`fastpath-watch.md`), for the I2
gates or for an incident's minutes.

The decide path's slow passes (`at_edge.*`) end at the forwarding. The rest
of an authorize's way, to Python and back, is timed for every authorize the
edge passes with the internal token, with or without `-edge-decide`
(`fastpath/internal/edge/pass_timing.go`). Every settle (`POST
/internal/gateway/settle`) and every stream heartbeat (`POST
/internal/gateway/heartbeat`) the edge passes to Python with the internal
token is timed the same way, each on its own timer. The timing starts when
the handler runs, so the balancer's connection to the edge, the accept queue
and the read of the request's headers fall outside every phase: a small
`edge_ms` does not clear the edge's front door.

- `fastpath edge pass slow: ...`: one line for each authorize pass over
  500 ms in all, at most 30 in each counts period (so up to 60 can fall in
  one minute across a period's end).
  - `status` is Python's (`unreached` when no answer came). `aborted=true`
    means the proxy's copy of the answer broke off: the caller hung up, or
    Python's answer stopped short. The caller did not get it whole. `cut=true`
    means the pass was aborted or ended with no status from Python while the
    caller had not gone when the pass's outcome was first known (as `cut` in
    the totals, below).
  - Five phases add up to `total_ms`: `edge_ms` (arrival to forwarding),
    `conn_ms` (forwarding to a connection to Python), `write_ms`,
    `python_ms` (request written to Python's final response headers, less
    the time the edge spent forwarding a 1xx answer to the caller meanwhile;
    when Go's transport retried a request, the earlier attempt's time is in
    `conn_ms`, Python's own work before it closed the connection included,
    since the edge cannot tell whether Python saw it, so `added` may
    overstate such a pass but never understates it)
    and `response_ms` (the final headers to the answer written back, or to
    the abort, plus that 1xx forwarding; only the first 16 interim answers'
    forwarding is kept, and any later one's counts in `python_ms`, so `added`
    may understate such a pass but never overstates it). A phase whose end
    never came takes
    the rest. So a pass whose caller's request is cancelled while it waits
    for Python's final headers keeps the rest in `python_ms`, Go's transport
    closing its connection to Python included (a TLS close can take a second
    or more): once the caller has gone, nothing more is added to its request,
    so none of that time counts in `added`, and the pass is not `cut`. Go's
    transport can report a failure of Python's answer (headers it cannot
    read, or a body that breaks off) after it has closed that connection or
    while it is closing it, and the pass takes the caller's state and
    Python's end when Go reports it: a caller that leaves during a close
    done before the report is read as gone and the pass is not `cut`, while
    one that leaves during a close still running after it can read as
    present. A close before the headers counts in `python_ms`;
    a failed read of the answer's body, close included, counts in
    `response_ms` and so in the added time, since the edge cannot tell it
    from its own: it can overstate the added time, never understate it.
    That needs Python's answer to fail and the close to be slow (a TLS close
    notification is a small write the kernel normally takes at once).
    `phase` names the longest.
  - `body_ms` is the time spent inside reads of the incoming request's body,
    whether the edge read it before forwarding (the settle and heartbeat
    branches, the boot check) or the transport read it while writing to
    Python. A pending incoming read counts in `body_ms` for as long as it is
    pending, up to the pass's end, whichever phase runs beside it (the five
    phases still add up to `total_ms`), and `added` subtracts `body_ms` once
    (clamped at zero).
  - `connection` is `idle` (taken from the pool, with `idle_ms`), `handed`
    (no idle one was free: the pass waited until another put one back,
    freed or freshly dialed), `new` (its own dial) or `none`.
  - `dns_ms`, `connect_ms` and `tls_ms` time this pass's own dial, if it
    made one. On a `new` line they break down `conn_ms`. On an `idle` or
    `handed` line they are a dial that lost the race and was kept for the
    pool. On a `none` line they are a dial that failed or was cut short. A
    dial still running when the pass ended reads 0.
  - `dns_errors`, `connect_errors`, `tls_errors` and `write_errors` count
    failed attempts. A dial over several addresses can fail on one and
    connect on the next, so an error does not mean the pass failed.
- `fastpath edge pass: ...`: the authorize pass counts since the last such
  line. The line is written by the first pass after a minute has passed, and
  the last one when the service stops, so a quiet node writes none.
  - `seconds` is the span covered.
  - `connection` counts passes by connection kind, and `aborted` the
    aborted ones.
  - `conn_wait` buckets the `conn_ms` of each pass that found no idle
    connection (`new` or `handed`), from `le_10ms` to `gt_2s`. A lost SYN
    is resent after a second, then again two seconds later, so lost SYNs
    show up as `le_2s` and `gt_2s`.
  - `slow_by_phase` counts slow passes by `phase`. `unlogged` counts slow
    passes past the 30 lines. `dropped` counts slow lines the writer's queue
    could not take: the lines go through one writer goroutine, so a slow
    log never holds a pass. If a counts line cannot be queued, that period's
    tally is kept and merged into the next period's (with `seconds` spanning
    both) so no pass is lost from the counts.
  - `added` buckets each pass's time in all less its `python` phase and
    less its `body_ms` (what the edge, the connection, the write outside
    caller body reads and the copy back added), in `le_5ms`, `le_10ms`,
    `le_25ms`, `le_50ms`, `le_100ms`, `le_250ms`, `le_1s` and `gt_1s`.
    Every pass of the period is counted in one bucket.
    The `python` phase begins at the later of the transport's `WroteRequest`
    report and the return of the last `Write` on that connection before
    Python's final response headers. The edge's and service's HTTP/1.1 transport
    (`edge.NewTransport`) wraps each connection (above TLS for HTTPS) to record
    when each `Write` returns, so a blocked final buffer flush lands in `write`
    and `added` rather than `python`. A request whose write failed, whether
    `WroteRequest` or a `Write` on its connection told of it, has no `python`
    phase: its time after the failure is the write's, and it counts once in
    `write_errors`. It forwards `CloseWrite` where the
    connection has it, so an upgraded connection half-closes as on main. It
    offers in TLS the protocols its config names less `h2`, and none when the
    config names none or the request is a WebSocket upgrade, as main's
    transport does.
- `fastpath edge settle pass slow: ...`: the same fields as
  `fastpath edge pass slow: ...`, for each settle passed to Python with the
  internal token that took over 1 s in all, at most 30 in each counts period.
  A settle the edge answers itself is not a pass and is not timed, and a
  settle passed without the internal token is not timed.
- `fastpath edge settle pass: ...`: the same fields as
  `fastpath edge pass: ...` (including `added`), counting settles apart from
  authorizes and heartbeats each period, written by the first settle pass
  after a minute has passed and when the service stops. Its writer goroutine
  and queue are its own, so timing never holds a settle.
- `fastpath edge heartbeat pass slow: ...`: the same fields as
  `fastpath edge pass slow: ...`, for each stream heartbeat passed to Python
  with the internal token that took over 1 s in all, at most 30 in each
  counts period. A heartbeat the edge answers itself is not a pass and is
  not timed, and a heartbeat passed without the internal token is not timed.
- `fastpath edge heartbeat pass: ...`: the same fields as
  `fastpath edge pass: ...` (including `added`), counting stream heartbeats
  apart from authorizes and settles each period, written by the first
  heartbeat pass after a minute has passed and when the service stops. Its
  writer goroutine and queue are its own, so timing never holds a heartbeat.
- `fastpath edge pass total: process=<id> started_ms=<ms> last=<0|1> at_ms=<ms> totals={...}`,
  `fastpath edge settle pass total: process=<id> started_ms=<ms> last=<0|1> at_ms=<ms> totals={...}`
  and
  `fastpath edge heartbeat pass total: process=<id> started_ms=<ms> last=<0|1> at_ms=<ms> totals={...}`:
  each timer's running totals since the process started, written whole at once
  when the writer starts (`last=0`), every minute whether or not any pass came
  (`last=0`), and once more at shutdown (`last=1`), after which that timer
  writes no totals line. The edge serves, and the node takes its ring
  row, only once its writes of the three start lines have returned. A
  node whose lines never come fails at `StartStall`, and one that comes to
  its ring join at or after a quarter of `StartStall` (15 s), its lines late
  or anything else, fails there; neither takes its ring row, and it then
  exits as a stalled start does, whether or not its standard error still
  drains. A stop (`SIGTERM` or
  `SIGINT`; a `SIGUSR1` leave does not count) ends the wait at once, and
  the node takes no ring row.
  - `process` is the same process id the settles' totals line uses.
  - `started_ms` (Unix milliseconds) is the time the process's edge was
    created, from the edge's clock. A reader uses it to tell a process that
    started within a span from one whose earlier lines were lost.
  - `at_ms` (Unix milliseconds) and `totals` are taken under the one lock
    that counts each pass, so a line holds exactly what was counted by its
    time. All three timers' snapshots are captured before writing any of them,
    so a blocked write on one timer does not delay another timer's snapshot.
  - `totals` is
    `{"passes":N,"aborted":N,"cut":N,"added":{"le_5ms":N,...,"gt_1s":N},"status":{"200":N,"202":N,...,"none":N}}`:
    every `added` bucket is written in bucket order, zeros included, and
    `status` counts Python's answer status as the proxy received it, or
    `none` when no answer came, keys sorted. A status Go's server cannot
    write (below 100 or above 999) counts as `none`: the caller gets no
    answer. `cut` counts the passes that were
    aborted or ended with `none` while the caller had not gone (its request's
    context not done and no write to it failed) when the pass's outcome was
    first known: when the call to Python failed (when a read of the
    caller's request body or a write of the request to Python failed, for
    a request Python never answered), when Python
    answered with a
    status that cannot be written or a 101 the proxy will not switch to, when
    a read of Python's answer failed, when the proxy dropped Python's answer,
    or else when the pass ended. A caller that hangs up partway through its
    body can fail that read before its request's context is done; it then
    reads as present and, if Python never answered, the pass counts as
    `cut`: the count can overstate cuts there, never understate them.
    `knowCaller` in
    `fastpath/internal/edge/pass_timing.go` says how those readings are
    ordered. Each outcome reads the caller as soon as Go reports it, not at
    the failure's own instant, which no reading can reach: a caller that
    leaves in the moment between (a few instructions, unless that goroutine
    is paused there) reads as gone, so a failure on Python's side and the
    caller's leaving at nearly the same moment can count as the caller's.
    A reading taken before each read or write instead would count every
    caller that hangs up mid-answer as a cut. A 101 answer's
    tunnel, which Go's proxy copies itself, counts the pass aborted when a
    read, a write or a half-close on it fails: on Python's side as a failed
    read of Python's answer, on the caller's side as a failed write to the
    caller. A side's end, a half-close the side cannot do, or a failure after
    the proxy closed that side, is not a failure. A failure on Python's side
    reads the caller by its request's context alone, since the two sides are
    copied on their own goroutines and a failed write to the caller cannot be
    ordered against it: a tunnel that breaks on both sides counts as `cut`
    (it can overstate cuts, and a failure on the caller's side never hides
    the edge's). Go's proxy returns as soon
    as either side's copy reports an error (a half-close it cannot do
    included), without waiting for the other, and closes Python's side as it
    returns, so a failure on Python's side whose copier has not begun its
    reading of the caller (which marks the failure) by the time the pass's
    end begins its own reading is not counted, nor is a failed write to the
    caller that the pass's end has not seen when it reads the caller. The gateway's settles never
    ask for a tunnel. A 101 the proxy does not
    switch to (an `Upgrade` other than the one asked for) or cannot complete
    (a failed hijack, or a 101 it cannot write to the caller) counts the pass
    aborted with Python's status. The proxy answers the first two with its
    own 502; after a failed 101 write the caller gets no answer, or part of
    the 101.
    Every pass counted in `passes` is in
    one `added` bucket and one `status`. A caller that holds back the end of
    its body after Python has answered (an early 413) is waited for by Go's
    server outside the timed body, and that wait counts in `added`.
    What a pass does not time, all of it Go's own work rather than the
    edge's: the terminating chunk of a chunked answer, which Go's server
    writes after the handler returns, so a caller that stops reading just
    before it is not seen; the automatic 100 Continue, which Go's server
    writes inside the first read of the caller's body, so it counts in
    `body_ms`; and Go's transport returning a connection to its idle pool
    before it hands over an empty answer's headers, which counts in
    `python`; and the headers of an answer with no body, which Go's server
    writes after the handler returns unless the proxy's own immediate flush
    comes first, as on main, so a blocked or failed write of them by the
    server is not seen. The first two, and a blocked write of the
    last, wait on a caller that is not reading, which the gateway, reading
    each answer whole, does not do; a failed write of the last means the
    caller has gone; the third needs another connection's close to stall
    under the pool's lock.
  - The totals are for the settle route's weight gate, which PR #3818 adds and
    which is not merged yet.
- `fastpath edge proxy error: dropped=N`: the reverse proxy's own error log
  also writes through a bounded queue and the pass timing logger, separate
  from Go's standard logger, so a request never waits for a timing or proxy
  error line; lines that do not fit are dropped and counted in this line when
  the queue drains or at shutdown. Every line, Go's own included, still goes
  to standard error, which takes one write at a time. When it cannot take
  more bytes, a line Go's transport logs while holding a connection's lock
  (an unsolicited response on an idle connection) waits, as on main.

No line carries a body, an id, a key, a path or an address. The slow lines
of a span, and the counts:

```bash
gcloud logging read 'logName="projects/quill-cloud-proxy/logs/fastpath_journal" AND jsonPayload.MESSAGE:"fastpath edge pass slow"' \
  --project=quill-cloud-proxy --freshness=1h --limit=1000 \
  --format='table(timestamp,labels."compute.googleapis.com/resource_name",jsonPayload.MESSAGE)'
gcloud logging read 'logName="projects/quill-cloud-proxy/logs/fastpath_journal" AND jsonPayload.MESSAGE:"fastpath edge pass: seconds"' \
  --project=quill-cloud-proxy --freshness=1h --limit=1000 \
  --format='table(timestamp,labels."compute.googleapis.com/resource_name",jsonPayload.MESSAGE)'
gcloud logging read 'logName="projects/quill-cloud-proxy/logs/fastpath_journal" AND jsonPayload.MESSAGE:"fastpath edge settle pass slow"' \
  --project=quill-cloud-proxy --freshness=1h --limit=1000 \
  --format='table(timestamp,labels."compute.googleapis.com/resource_name",jsonPayload.MESSAGE)'
gcloud logging read 'logName="projects/quill-cloud-proxy/logs/fastpath_journal" AND jsonPayload.MESSAGE:"fastpath edge settle pass: seconds"' \
  --project=quill-cloud-proxy --freshness=1h --limit=1000 \
  --format='table(timestamp,labels."compute.googleapis.com/resource_name",jsonPayload.MESSAGE)'
gcloud logging read 'logName="projects/quill-cloud-proxy/logs/fastpath_journal" AND jsonPayload.MESSAGE:"fastpath edge heartbeat pass slow"' \
  --project=quill-cloud-proxy --freshness=1h --limit=1000 \
  --format='table(timestamp,labels."compute.googleapis.com/resource_name",jsonPayload.MESSAGE)'
gcloud logging read 'logName="projects/quill-cloud-proxy/logs/fastpath_journal" AND jsonPayload.MESSAGE:"fastpath edge heartbeat pass: seconds"' \
  --project=quill-cloud-proxy --freshness=1h --limit=1000 \
  --format='table(timestamp,labels."compute.googleapis.com/resource_name",jsonPayload.MESSAGE)'
gcloud logging read 'logName="projects/quill-cloud-proxy/logs/fastpath_journal" AND jsonPayload.MESSAGE:"fastpath edge pass total: "' \
  --project=quill-cloud-proxy --freshness=1h --limit=1000 \
  --format='table(timestamp,labels."compute.googleapis.com/resource_name",jsonPayload.MESSAGE)'
gcloud logging read 'logName="projects/quill-cloud-proxy/logs/fastpath_journal" AND jsonPayload.MESSAGE:"fastpath edge settle pass total: "' \
  --project=quill-cloud-proxy --freshness=1h --limit=1000 \
  --format='table(timestamp,labels."compute.googleapis.com/resource_name",jsonPayload.MESSAGE)'
gcloud logging read 'logName="projects/quill-cloud-proxy/logs/fastpath_journal" AND jsonPayload.MESSAGE:"fastpath edge heartbeat pass total: "' \
  --project=quill-cloud-proxy --freshness=1h --limit=1000 \
  --format='table(timestamp,labels."compute.googleapis.com/resource_name",jsonPayload.MESSAGE)'
```

For step 13's heartbeat comparison (`fastpath/internal/edge/heartbeat.go` and
`heartbeat_compare.go`), each node also logs three lines to
`fastpath_journal` under `labels."unit"="fastpath.service"`:

- `fastpath edge heartbeats: arrived=<n> answered=<n> ends={...} diffs={...} reasons={...}`:
  per-minute counts of heartbeats entering the edge comparison, their end
  head-words, difference classes (`accept_vs_refuse`, `refuse_vs_accept`,
  `refusal_status`, `refusal_reason`, `seq`, `cap_micro`, `running_micro`,
  `clamped_running`, `answer_body`, `owner_accepted`, `owner_stale`,
  `owner_rejected`, `owner_invalid`), and sub-reasons.
- `fastpath edge heartbeats total: metric=edge_heartbeats process=<hex> last=<0|1> at_ms=<epoch> totals={...} held_back={...}`:
  cumulative per-process totals written whole once a minute (also when quiet,
  `totals={}`), with those of step 14's hundredth among them in `held_back`, and
  with `last=1` once its last heartbeat drains; read by
  `scripts/fastpath/comparison_day.py --of edge_heartbeat`.
- `fastpath.heartbeat_differs authorization_id=<id> seq=<n> what=<class> edge_status=<n> edge_reason=<word> python_status=<n> python_reason=<word> trace=<id>[ reread=failed]`:
  one ERROR line per heartbeat where the edge's pre-owner verdict differed
  from Python's after row-change reconciliation. With `what=owner_answer` it is
  of step 14 instead: what the node's front door answered is not what the edge's
  rules expect, Python was asked and is not compared (`python_status=0
  python_reason=owner.<status>`), and the line ends with
  `owner_before=<number|unsaid> owner_rule=<rule|->`, the number that the lease's
  owner had before this one and the rule that it named. With `unsaid` no owner may
  have been asked: the front door itself gives `owner.invalid` for an envelope that
  it cannot open. No per-heartbeat apart lines
  are written: owner refusals (`owner_refused`, by
  `X-TR-Heartbeat-Refusal-By: owner`), retries (`owner_retry`, `retry`),
  reconciled row races (`row_changed`), and `unanswered` are counted on the
  totals line alone.

```bash
gcloud logging read 'logName="projects/quill-cloud-proxy/logs/fastpath_journal" AND labels.unit="fastpath.service" AND (jsonPayload.MESSAGE=~"^fastpath[.]heartbeat_differs " OR jsonPayload.MESSAGE=~"(^| )fastpath edge heartbeats( total)?: ")' \
  --project=quill-cloud-proxy --freshness=1h \
  --format='table(timestamp,labels."compute.googleapis.com/resource_name",jsonPayload.MESSAGE)'
```

## Refilling a lease that stopped at a gap

A stopped lease stays reserved until it is refilled, and the auditors book,
reap and release nothing of it meanwhile. Refill it within the day all the same.
What a refill needs ages with the lease: it takes none whose archive's lag was
sampled 30 days and 23 hours after the grant or later, and step 5 asks for logs
back to the grant, some of which are kept for 30 days.
`fastpathctl refill` reads the lease's records from the settle log's archive,
applies them by the auditor's own rules, and stores the lease's end
(`docs/design/fast-admission-and-batched-settlement.md`, section 4.8). The
auditors then close the lease as any other.

An auditor also stops a lease that was granted 25 days ago or more and has no
end stored, or that has no `granted_at`, though no record need be missing: the
gap is then the number after the last one applied. The alert is the same, and
such a lease has at most some days left.

**Who runs it.** A person, with a login that may read the archive's bucket and
the subscription's metric in Cloud Monitoring, and read and write the database
(`roles/spanner.databaseUser`). One that can only read it gets as far as the
question, and fails at the first write. The nodes' account may not read the
bucket, on purpose. Use the `fastpathctl` of the release that the nodes run, or,
while its usage has no `refill`, of the newest release.

1. Read the lease. The alert has its id alone, and this finds the rest:

   ```bash
   gcloud spanner databases execute-sql trusted-router --instance=trusted-router-nam6 --project=quill-cloud-proxy --priority=low --timeout=15s --sql="SELECT workspace_id, region, state, gap_seq, applied_seq, boundary_seq, granted_at, CURRENT_TIMESTAMP() AS now FROM tr_lease@{FORCE_INDEX=tr_lease_by_id} WHERE lease_id='LEASE'"
   ```

   Each region has a settle log and an archive of its own, and the refill reads
   the one of the lease's `region`. Put that region in place of REGION, in the
   shell that makes the reads of step 5:

   ```bash
   case REGION in
     us-central1) TOPIC=settle-log ARCHIVE=settle-log-archive BUCKET=tr-fastpath-archive-settle-log-quill-cloud-proxy ;;
     us-east4) TOPIC=settle-log-us-east4 ARCHIVE=settle-log-archive-us-east4 BUCKET=tr-fp-settle-log-us-east4-quill-cloud-proxy ;;
     *) unset TOPIC ARCHIVE BUCKET; echo "not a region with an archive: stop" ;;
   esac
   ```

   If it was granted 25 days ago or more, make the reads of step 5 now, before
   anything else, with FROM the grant and TO now, and keep all that they print:
   its first days are the next that the logs drop. Step 5 then needs only the
   time since.
2. Turn the workspace off with `fastpathctl disable`, also when its switch is
   off already, since the enabler can turn one off and leave its leases to be
   renewed (`fastpath-turn-off.md`), and wait until `fastpathctl -database "$DB" status
   WORKSPACE` counts no open lease. It names none, so wait for all of them. The
   ticker drains a lease some minutes after its expiry. An owner that still
   renews it has to be revoked, which turning the workspace off does.
3. Wait ten minutes more, so that the archive has a tick after the lease's
   fence and has passed it by the margin.
4. Run it. The limit covers the reading and your answer:

   ```bash
   ./fastpathctl -database "$DB" -timeout 60m refill WORKSPACE LEASE
   ```

5. It reads, writes nothing yet, and asks you to confirm two things for a time
   that it prints. Establish both before you type `yes`. FROM is the grant that
   it printed, and TO the sample.
   - **Nobody changed the settle log's topic or its archive subscription.** Its
     settings are still those of `infra/fastpath.tf` (us-east4's are in
     `infra/fastpath_second_region.tf`). The first command prints
     the bucket, `maxDuration: 60s`, a retention of 31 days (2678400s), `ACTIVE`
     and the topic, and neither prints a filter, a transform, a schema or a
     dead-letter policy:

     ```bash
     gcloud pubsub subscriptions describe "${ARCHIVE:?}" --project=quill-cloud-proxy --format='yaml(state,topic,messageRetentionDuration,filter,messageTransforms,deadLetterPolicy,cloudStorageConfig)'
     ```

     ```bash
     gcloud pubsub topics describe "${TOPIC:?}" --project=quill-cloud-proxy --format='yaml(messageTransforms,schemaSettings)'
     ```

     Two records that do not depend on each other have each change and each seek:
     the audit logs, and the metrics of Pub/Sub. Both can be late. The logs keep
     a seek for 30 days, so for an older lease the answer is no unless step 1's
     reads have its first days, and only a login with the role Private Logs Viewer
     sees one. So, now that the question is on
     the screen, make an entry of your own, and repeat the second command until
     it prints a time after the first one's:

     ```bash
     gcloud pubsub topics get-iam-policy "${TOPIC:?}" --project=quill-cloud-proxy
     ```

     ```bash
     gcloud logging read 'logName:"cloudaudit.googleapis.com%2Fdata_access" AND protoPayload.serviceName="pubsub.googleapis.com" AND protoPayload.resourceName="projects/quill-cloud-proxy/topics/'"${TOPIC:?}"'"' --project=quill-cloud-proxy --freshness=1h --limit=1 --format='value(timestamp,protoPayload.methodName)'
     ```

     Wait ten minutes more. Then the logs must print nothing:

     ```bash
     gcloud logging read 'logName:"cloudaudit.googleapis.com" AND protoPayload.serviceName="pubsub.googleapis.com" AND protoPayload.resourceName=("projects/quill-cloud-proxy/topics/'"${TOPIC:?}"'" OR "projects/quill-cloud-proxy/subscriptions/'"${ARCHIVE:?}"'") AND NOT protoPayload.methodName:("Get" OR "List" OR "IamPolicy") AND timestamp>="FROM" AND timestamp<="TO"' --project=quill-cloud-proxy --format='value(timestamp,protoPayload.methodName,protoPayload.resourceName)'
     ```

     and the metrics nothing but their three names:

     ```bash
     (set -o pipefail
     for M in "subscription/seek_request_count subscription_id=\"${ARCHIVE:?}\"" "subscription/config_updates_count subscription_id=\"${ARCHIVE:?}\"" "topic/config_updates_count topic_id=\"${TOPIC:?}\""; do
       echo "${M%% *}:"
       curl -sS --fail-with-body -G -H "Authorization: Bearer $(gcloud auth print-access-token)" https://monitoring.googleapis.com/v3/projects/quill-cloud-proxy/timeSeries \
         --data-urlencode "filter=metric.type=\"pubsub.googleapis.com/${M%% *}\" AND resource.labels.${M#* }" \
         --data-urlencode "interval.startTime=FROM" --data-urlencode "interval.endTime=$(date -u +%Y-%m-%dT%H:%M:%SZ)" |
         jq -nr '[inputs] | if map(type) == ["object"] then .[0] else error("no answer") end | .error.message // if [.executionErrors, .unreachable, .nextPageToken] | any(. != null and . != [] and . != "") then "incomplete" else empty end, (.timeSeries[]? | (.metric.labels.operation_type // "seek") as $what | select($what != "get" and $what != "get_iam_policy") | .points[] | select(.value.int64Value != "0") | "\(.interval.endTime) \($what)")' || echo incomplete
     done)
     ```

     Anything else that either prints makes the answer no, whatever the change was
     for. A longer retention, say, does not bring back what had expired before it.
     `incomplete` is no answer, with or without a reason before it: ask again. It
     is also no while https://status.cloud.google.com shows an incident of Cloud
     Logging, Cloud Monitoring or Pub/Sub that is not over: an empty answer proves
     nothing then. Run the refill again when it is.
   - **Nobody deleted or replaced an object of the archive.** The bucket refuses
     both for an object's first 35 days (`retention_policy` in the
     same file), so what is left to ask is whether it did so for all of
     that time. The first of these gives the rule and since when it holds, which
     has to be 35 days (3024000 seconds) and before the grant, and no
     `versioning_enabled`, with which a delete would go through and leave an old
     version. The second prints nothing if nobody changed the bucket since:

     ```bash
     gcloud storage buckets describe "gs://${BUCKET:?}" --format='yaml(retention_policy,versioning_enabled)'
     ```

     ```bash
     gcloud logging read 'logName:"cloudaudit.googleapis.com%2Factivity" AND protoPayload.methodName:("storage.buckets.update" OR "storage.buckets.delete" OR "storage.buckets.create") AND protoPayload.resourceName="projects/_/buckets/'"${BUCKET:?}"'" AND timestamp>="FROM"' --project=quill-cloud-proxy --format='value(timestamp,protoPayload.methodName,protoPayload.resourceName)'
     ```

   If you cannot establish either, type anything else. Nothing is written, and
   the lease stays reserved.
6. Read the answer. `"done":true` with exit 0 is a finished refill. Exit 3
   says in `why_not` which condition does not hold:

   | `why_not` says | What to do |
   |---|---|
   | not stopped at a gap, or already has a stored boundary | An earlier run may have finished it, with its answer lost. Read the row again, as in step 1. |
   | not draining | Step 2. |
   | no qualifying fence tick, or has not caught up | Wait some minutes and run it again. If it stays, see [Subscription lag](#subscription-lag). |
   | below the gap | The archive has all that was published before the fence tick, and no record as high as the gap, so waiting does not help. A lease that its age stopped can say so with nothing lost. But it says so before it asks what step 5 has you establish, so by itself it proves nothing of what was there. Stop, make step 5's reads all the same, and keep them: a person decides, from those, this answer and the lease's row. Until then its holds stay reserved. |
   | the archive is missing a number | A publish that timed out can be stored later. Run it again after an hour. If the record is still missing, stop: a person decides what the lease is charged. |
   | a message cannot be decoded, is another lease's, or two copies of one number differ | Stop, and keep the files. This is a fault in the code or in the log. |
   | no `granted_at`, or not within 31 days of it | Stop. The log may no longer have all of it. |
   | the lag sample is missing | It says what was wrong. With no point in the last ten minutes, run it again. A wrong unit, or more than one series, does not go away: stop. |
   | declined by operator | You did not type `yes` and Enter. |
   | the lease changed | Run it again. It goes on from what is stored. |

   Any other error is exit 1. Run it again: a refill that ended part way goes
   on where it stopped, and books nothing twice. If the same error comes back,
   stop. One that names a file which the bucket holds only as an old version
   means that a record may be gone.

   In the lease's row, read again as in step 1, no `gap_seq` and a `boundary_seq`
   say that the refill is done: go on with step 7. With neither, the lease did
   not stop at a gap, and there is nothing to refill.
7. Wait until `status WORKSPACE` counts no open and no draining lease, and run
   `audit WORKSPACE`. Turn the workspace on again only when that exits 0.

## Subscription lag

The incident's resource names the subscription. One of us-east4 has the same
name with `-us-east4` at its end, and so do its topics. Its archives are the
buckets `tr-fp-settle-log-us-east4-quill-cloud-proxy` and
`tr-fp-records-us-east4-quill-cloud-proxy`. In the commands of this section and
of the next two, put those names for such an incident.

- `stager`: full records are not being staged, which can delay pending work
  for packs with a `settle` or `reap` winner waiting on a staged body
  (refund- or release-only packs, outcome messages and retired leases do not
  depend on `stager`). Its subscription keeps unacknowledged messages 31 days.
- `settle-log-archive`, `records-archive`: the archives are not being
  written. Nothing is lost while a message is in its subscription: these two,
  `auditor` and `stager` each keep unacknowledged messages 31 days. A lease
  stopped at a gap needs
  the settle log's archive, so fix `settle-log-archive` first.

  These are Cloud Storage subscriptions: Pub/Sub's own writer, not ours,
  writes a file every `max_duration` (60 s) and acknowledges the messages
  in it, so their oldest message rests near a minute. To tell a writer
  that fell behind for a while from one that stopped, check the
  subscription's state is `ACTIVE`
  (`gcloud pubsub subscriptions describe settle-log-archive --project=quill-cloud-proxy --format='value(cloudStorageConfig.state)'`;
  `PERMISSION_DENIED` or `NOT_FOUND` means the bucket or its grant to
  Pub/Sub's service agent changed), that new files are still landing
  (`gcloud storage ls -l "gs://tr-fastpath-archive-settle-log-quill-cloud-proxy/settle-log/$(date -u +%Y-%m-%d)T*" | tail -4`;
  the bucket keeps every file, so list one day's prefix, not the whole bucket,
  and just after 00:00 UTC list the previous day's too),
  and that the age falls back. For `records-archive`, put `records` in
  place of `settle-log` in the subscription, the bucket and the prefix.
  A few minutes behind during a burst of settlements may be transient
  (2026-12-06, with a five-minute window then: about seven minutes past
  it, then back to its usual age on its own), but it is closed only once
  the age is back near a minute. If it stays behind with the state
  `ACTIVE`, whether or not new files are landing, check the Pub/Sub Cloud
  Storage troubleshooting steps (the bucket's write errors and the
  project's Pub/Sub and Cloud Storage quotas) before anything else.

### Record subscription lag at one hour

**TR Fast path: record subscription lag, one hour** (`ERROR`) watches only
`stager` and `records-archive` (`docs/design/fast-admission-terminals.md`
section 4.3). On a stalled subscription whose oldest message ages steadily
with continuous telemetry, the ten-minute alert (**TR Fast path:
subscription lag**) fires about fifty minutes before this one, though a
backlog can sit above ten minutes for hours before reaching one hour; either
way, a backlog past an hour is usually not a brief burst. Both policies leave
`evaluation_missing_data` unset (Cloud Monitoring's default): a gap in the
metric can delay either page, a violation already underway can complete its
five-minute duration during a gap (so a single violating sample followed by
missing data can still trip the page), and an open incident stays open
through a gap until a nonviolating sample arrives or `auto_close` expires
(24 hours here). Check the subscription's current age before assuming how
long the backlog has lasted.

Both subscriptions read the `records` topic. What depends on them differs
between a settle that is not marked and a marked one, Stage A
(`docs/design/fast-admission-terminals.md` section 4.3). Step 8 marks every
workspace (`TR_FASTPATH_SETTLE_MARK_PERCENT` in
`scripts/deploy/fastpath_lists.sh` says who), and a hundredth of what would be
marked stays with Python as the reference, so both kinds run, and a `stager`
outage delays the records of marked streams in every covered workspace:

- **A settle that is not marked:** the router itself writes the finalized authorization, generation
  record, activity row, benchmark sample and key usage in
  `typed_finalize_leased_result` (`src/trusted_router/storage_gcp.py`), and
  the settle record published to `records` (`full_record` in
  `src/trusted_router/services/fastpath_settle.py`) carries only `boot`,
  `kind`, `authorization_id`, `workspace_id`, `generation_id`, `model`,
  `charge` and `estimate`, not the full generation or key-usage payload. With
  `TR_FASTPATH_FULL_RECORD` on it carries those too (`full_record_v1`), for the
  record comparer alone: the router writes the rows all the same.
  What depends on each subscription differs by message kind:
  - `stager` (`fastpath/internal/auditor/staging.go`) acknowledges `outcome`
    messages without staging them, and acknowledges full records (`record`)
    for retired or missing leases without staging them; it stages `record`
    messages for unretired leases into `tr_lease_staged`.
  - Pending work (`fastpath/internal/auditor/pending.go`) requires a matching
    staged body (by authorization and digest) only for `settle` and `reap`
    winners; `refund` and `release` winners need no staged body (a pack with
    only refunds and releases writes its `disposition` rows and finishes
    without `stager`). For `settle` and `reap` winners, pending work
    publishes each winner's `outcome` message to `records`, writes the staged
    body into `tr_lease_record` as the current `generation` stand-in row
    (`fastpath/internal/store/records.go`; a node release up to `42d333d6d`
    writes the same body as an `activity` row too), marks the pack done
    and drops the staged rows.
  - `records-archive` copies every message on the `records` topic (both
    `record` and `outcome`) to Avro files in Cloud Storage; lag on
    `records-archive` alone delays those archive files without stalling
    `stager`, pending packs or lease retirement.
  So for these, `stager` lag holds up only pending packs (`pending_work_overdue`)
  that contain a `settle` or `reap` winner waiting on an unretired lease's
  full record (blocking their `tr_lease_record` stand-in writes, outcome
  publishes and lease retirement), while production generation records and
  key usage are still written by the router.
- **A marked settle (step 8):** the router
  stops writing those production rows inline for marked settles and publishes
  the full record carrying the finalized authorization, generation, activity,
  benchmark and key usage to `records`. `stager` stages that full record into
  `tr_lease_staged`, and the auditor writes those rows (including the
  generation record and key usage) from it. A record `stager` lost is
  published again from `records-archive` by a person
  ([A winner whose record is not staged](#a-winner-whose-record-is-not-staged)).

The `records` topic, `stager` and `records-archive` each keep unacknowledged
messages for 31 days (`infra/fastpath.tf`), so an observed message younger
than 31 days is still in the subscription, but the current
`oldest_unacked_message_age` cannot show that no older message already
expired past 31 days and left younger messages behind. Nothing in the
codebase records Pub/Sub retention drops or verifies `records-archive`
completeness (and Stage A's daily check comparing the lease's books with the
rows in `docs/design/fast-admission-terminals.md` section 9 is not built
yet). For `stager`, the codebase's only built-in signals when a needed full
record is missing are `pending_work_overdue` alerts
(`fastpath/internal/auditor/pending.go`) and unfinished pending packs
(`tr_lease_winners` with `work_done_at IS NULL` via index
`tr_lease_winners_by_work`, or per workspace in `fastpathctl status`); they do
not detect dropped `outcome` messages, retired-lease or non-winning full
records, or anything dropped from `records-archive`. An overdue alert or
unfinished pack does not by itself show a missing staged body, because outcome
publication, record writes and completion marking can also fail (see
`pending_work_overdue` in [The kinds](#the-kinds) above, and check
`fastpathctl status` and the auditor's logs). Outside the
codebase, check historical `oldest_unacked_message_age` beside
`ack_message_count` in Cloud Monitoring (and archived file continuity in the
bucket for `records-archive`), noting that telemetry gaps can hide past
peaks.

Check the subscription the incident names first:

- `stager`: check whether any fast path node's stager is running and
  acknowledging. On each node of the subscription's region (the list above has
  their zones), check that `fastpath` is active (`systemctl status fastpath`) and read the
  auditor's lines (`sudo journalctl -u fastpath --since '-2h' --no-pager | grep -E 'auditor:|stager|stopped after'`,
  see [The auditor's own lines](#the-auditors-own-lines)). Failed staging
  reads or writes log `auditor: spanner find lease of lease ID failed: CLASS`
  or `auditor: spanner stage records failed: CLASS` and nack the message; a
  stalled Spanner call trips the commit watchdog and restarts the unit.
  Check `pubsub.googleapis.com/subscription/ack_message_count` and
  `oldest_unacked_message_age` for `stager` in Cloud Monitoring to tell
  whether no node is acknowledging or the stager is draining slowly; take a
  goroutine dump before restarting a hung node (look for
  `auditor.(*Stager).Handle` in
  [A goroutine dump of a hung node](#a-goroutine-dump-of-a-hung-node)).
- `records-archive`: run the Cloud Storage subscription checks in
  [Subscription lag](#subscription-lag) above with `records` in place of
  `settle-log`: check that `cloudStorageConfig.state` is `ACTIVE`
  (`gcloud pubsub subscriptions describe records-archive --project=quill-cloud-proxy --format='value(cloudStorageConfig.state)'`),
  that new Avro files are landing under
  `gs://tr-fastpath-archive-records-quill-cloud-proxy/records/`, and if the
  state is `ACTIVE` while the age keeps climbing, check the bucket's write
  errors and the project's Pub/Sub and Cloud Storage quotas.

### Record subscription lag at seven days

**TR Fast path: record subscription lag, seven days** (`CRITICAL`) is the
louder page on `stager` and `records-archive`: an unacknowledged message
has waited more than seven days, so at most 24 days remain before Pub/Sub
drops it at 31 days (`docs/design/fast-admission-terminals.md` section
4.3). Because `evaluation_missing_data` is unset (Cloud Monitoring's
default), a gap in the metric can delay the page so fewer than 24 days
remain when it fires, a violation already underway can complete its
five-minute duration during a gap (so a single violating sample followed by
missing data can still trip the page), and an open incident stays open
through a gap until a nonviolating sample arrives or `auto_close` expires
(seven days here). Check the current `oldest_unacked_message_age` of the
subscription the incident names to see how much of the 31-day window actually
remains. The settle log's subscriptions (`auditor` and
`settle-log-archive`) are not in this policy or the one-hour policy; they
also keep a message 31 days, and are covered by **TR Fast path: auditor
lag**, **TR Fast path: auditor acknowledges nothing** and **TR Fast path:
subscription lag**.

Wake the on-call operator (this policy notifies the
`TrustedRouter Spanner on-call` channel at `CRITICAL`) and escalate to the
fast path and billing infrastructure owner right away rather than waiting
for business hours. If `records-archive` is stuck with state `ACTIVE` and
quotas clear, open a support case for Pub/Sub's Cloud Storage writer as
well.

What is at stake at 31 days depends on the subscription and message kind (the
current `oldest_unacked_message_age` bounds remaining retention only for the
oldest message still in the subscription and cannot show that no older message
already expired; the codebase has no retention-drop or archive-completeness
check, and for `stager`, `pending_work_overdue` and unfinished pending packs
surface overdue packs generally rather than proving a missing staged body on
their own; see the one-hour section above and `pending_work_overdue` in
[The kinds](#the-kinds) for those checks and Cloud Monitoring queries):

- **`stager` drops a message at 31 days:**
  - `outcome` messages and full records (`record`) for retired or missing
    leases, or copies no winner names: no effect on pending packs or lease
    retirement, because `stager` acknowledges `outcome` messages without
    staging them and retired leases need no staging
    (`fastpath/internal/auditor/staging.go`).
  - `refund` and `release` winners: unaffected on their own because they need
    no staged body (`fastpath/internal/auditor/pending.go`), though a pack
    sharing a commit with a `settle` or `reap` winner whose staged body is
    missing still waits as a whole.
  - Full records (`record`) matching an active `settle` or `reap` winner
    (`fastpath/internal/auditor/pending.go`): retries can publish identical
    records (`fastpath/internal/frontdoor/frontdoor.go`), and staging and
    pending work match by authorization and digest, so losing one message
    strands a pack only when no other matching copy survives (already staged
    or delivered on another message).
    - **A settle that is not marked:** the router writes production generation records and key
      usage itself in `typed_finalize_leased_result`
      (`src/trusted_router/storage_gcp.py`), and `full_record`
      (`src/trusted_router/services/fastpath_settle.py`) does not carry the
      full generation or key-usage payload, or carries it (`full_record_v1`,
      `TR_FASTPATH_FULL_RECORD`) for the record comparer alone. Losing that winning full record
      from `stager` with no surviving matching copy does not lose production
      generation records or key usage, but holds up that winner: its outcome
      record and its `tr_lease_record` stand-in
      (`fastpath/internal/store/records.go`) are not written, and its
      pack is not done, so its lease cannot retire. On a node with
      `-write-settles` the pack's other winners are written as each one's
      record is staged (`Pending.Do` in `fastpath/internal/auditor/pending.go`),
      so they are not held up by it.
    - **A marked settle (step 8):** the
      router stops writing production rows inline for marked settles, and the
      auditor writes each confirmed marked settle's finalized authorization,
      generation record, activity row, benchmark sample and key usage from
      the staged full record. Losing that winning full record from `stager`
      with no surviving matching copy forces recovery from `records-archive`;
      those production rows are lost only if `records-archive` also retains no
      matching copy before its 31-day retention expires. The charge itself is
      not lost: it stays in the lease's books, and the daily check comparing
      the lease's books with the rows
      (`docs/design/fast-admission-terminals.md` section 9, not built yet)
      finds a charge with no record.
- **`records-archive` drops a message at 31 days:** loses that archived Avro
  copy of the `records` topic message (`record` or `outcome`) in Cloud
  Storage. Alone, this does not stall `stager`, stick pending packs or block
  lease retirement, and loses no production rows for messages `stager` staged
  in time. For a winning `settle` or `reap` full record, if no other matching
  archived copy survives, it removes the archive fallback needed if `stager`
  also has no surviving matching copy (today, to finish that stuck pack; in
  Stage A, to recover a confirmed marked settle's production generation record
  and key usage). For an `outcome` message, it loses the archived outcome copy.

If `stager` drops a message after 31 days, the archive bucket's Avro files
(`gs://tr-fastpath-archive-records-quill-cloud-proxy/records/`, named by
the minute written; the bucket has no lifecycle expiration rule, and
`prevent_destroy = true` protects the bucket itself from Terraform
destruction) are the way back, provided `records-archive` wrote the record
before its own 31-day retention expired. No code searches the archive
(`docs/design/fast-admission-terminals.md` section 4.3): the next section says
how a person does.

### A winner whose record is not staged

A pack waits for the full record of each settle and reap in it, for as long as
it takes: nothing gives up on one, and the lease is not retired before. So a late
record needs no repair, only to be staged. Nor does a settle whose rows Spanner
refuses: it is tried again in its turn, and is written once the cause is mended.

1. Read the pack that the alert names, by its key:

   ```bash
   gcloud spanner databases execute-sql $DATABASE \
     --instance=$INSTANCE --project=$PROJECT --priority=low --timeout=10s \
     --sql="SELECT SAFE_CONVERT_BYTES_TO_STRING(pack) FROM tr_lease_winners WHERE workspace_id='WORKSPACE' AND lease_id='LEASE' AND commit_version=VERSION"
   ```

   Each winner has its authorization's id in the lease (`a`), its `kind`, its
   `charge` and its `work`: the record's SHA-256 (`digest`, base64) and, for a
   settle, when a front door began to publish the record and when that was
   acknowledged (`began`, `acked`).
2. See which of its settles and reaps have their record staged: the one with the
   winner's `a` **and** its `digest`, which are the table's key. Another record
   of the same request, that did not win, can be there too and is no help. Name up
   to 100 winners at a time:

   ```bash
   gcloud spanner databases execute-sql $DATABASE \
     --instance=$INSTANCE --project=$PROJECT --priority=low --timeout=10s \
     --sql="SELECT authorization_id, TO_BASE64(record_digest) AS digest, publish_time FROM tr_lease_staged WHERE (authorization_id='A1' AND record_digest=FROM_BASE64('DIGEST1')) OR (authorization_id='A2' AND record_digest=FROM_BASE64('DIGEST2'))"
   ```

   If all of them have, no record is missing: what holds up the pack is a Spanner
   call that fails (`auditor: spanner CALL failed:` with its class: a read of the
   staged records or of the settles' rows, the write of either, or the mark that the
   pack is done), a publish that does (with `-write-settles`, `auditor: publishing a
   pack's outcomes failed:`; without it no line says so, and the `records` topic's
   `pubsub.googleapis.com/topic/send_request_count` by `response_class` shows the
   requests that Pub/Sub refused, and no more: one that it took counts there as a success,
   though its answer was lost or came too late), or a winner whose work cannot be read
   (`unreadable_pending_work`). With `-write-settles` it can also be rows that Spanner
   refuses (`refused` in the `settle rows:` line, and an `auditor: settle rows refused:`
   line with the settle and the class of Spanner's error), or a staged record that it
   does not give (`auditor: a staged record refused:`).
3. If the `stager` subscription, or another region's (`stager-REGION`), still has
   messages older than `acked`, it is behind, and the record is most likely among
   them: see [Subscription lag](#subscription-lag). It is staged and written by
   itself.
4. Only if none of them has anything that old, look in the archive. Each region
   has its own, and a front door sends a record to its own region's before it asks
   the lease's owner. So once both regions have nodes, look in the other region's
   too before you call a record lost: the lease's region does not say which. The files
   are named by the minute they were written: begin a minute before `began` and go
   on in the order of their names. Most records are there within minutes, and none
   comes later than 31 days and a minute after `acked`. The message is the one
   whose attribute `authorization` is the winner's `a`, whose `kind` is `record`
   and whose `data` has that SHA-256. A reap's has no `began`, nor has a settle's
   that came by a front door of an older release: begin when the first request
   of the lease was admitted (the earliest `created_at` among its rows, step 6),
   and go on to the newest file. Its rows go 30 days after they are settled, so if
   any may have gone, begin with the archive's first file instead: it keeps every
   file there was. Before you call any record lost, go through the whole archive for
   the same `authorization` and SHA-256: an earlier try of the same settle can have
   published the same bytes before `began`.
5. Publish the message's `data` to the `records` topic again, byte for byte, with
   the same attributes. The stager stages it and the next sweep writes the winner.
   A wrong one does no harm, since a pack takes only the bytes that its digest
   names.
6. If it is nowhere, what is lost depends on whose rows they are. Its row is
   one of the lease's (the index `tr_gateway_authorization_by_lease`). A settle that is not marked, and every reap, has its rows written by the router,
   and a load generator's winner has none: nothing of a customer's is lost, and
   only the pack stays pending. A marked settle's row stays open with its charge in
   the lease's books alone. Settle that row only by a reviewed change of its own,
   from the pack's `charge`, and never by a refund: the customer was served.

## Auditor lag, and the auditor acknowledging nothing

The auditor is not keeping up, so records stop being checked and leases stop
draining. A member acknowledges the records of a live lease that it applied
once they are committed, most of them in its round of commits, once a
second, and a lease's records go to one member at a time: one member whose
round is stuck holds every lease whose key it has, and, as streams move,
takes more.

1. Read the members' own lines (below) on each auditor node, newest first.
   A watchdog line followed by a restart means the watchdog did its job:
   the alert closes on its own within minutes as the other members take
   the leases. Check the age falls back to seconds.
2. If it does not, or the lines show every member failing its Spanner calls,
   turn the pilot workspaces off (`fastpath-turn-off.md`), unless the cause
   is plain, such as a node replaced moments ago. Money stays consistent:
   a record is acknowledged only once its commit is durable, and every
   write is conditional on the version its member read.
3. Before restarting anything that hangs, take a goroutine dump (below):
   a restart erases what the hang was waiting on.
4. The `auditor` subscription drops a message 31 days after it was published,
   read or not. If one may have been dropped, or may be before the auditors
   catch up, start none before the fast path's owner has looked at the region's
   open and draining leases: a lease whose last records expired can close
   without their charges, and no alert says so
   (`docs/design/fast-admission-and-batched-settlement.md` section 4.8,
   Retention).

### The auditor's commit watchdog

Every Spanner call an auditor part makes has a 15 s deadline
(`auditor.StoreDeadline`); one that runs out is a failure whose outcome is
unknown, so the member reads the lease again and every write is
conditional on what it read: nothing is applied twice. Every auditor
Store call is watched: a Spanner call under way for a minute
(`auditor.CommitStall`), wherever it was made, fails the member. That is
the runtime's (the round of commits, a handler reading a lease, a lease
read again after a lost commit, a reap or a close), the ticker's (a ticker
wedged in a scan publishes no tick again, so no lease drains and its
reservation stays held), the pending work's and the stager's. The watchdog
reads each call's age, not the length of a round or of a drain: a backlog
of many batches, or many reaps, each call within its 15 s, runs on. What
trips it is a call that never returns, its deadline notwithstanding, as on
2026-10-26. The process logs

```
auditor: a spanner commit has been under way 1m0.2s, past 1m0s: the member stops so that the others take its leases
fastpath: service: auditor: auditor: a Spanner call ran past its limit, its deadline notwithstanding; the member stops so the others take its leases
```

and exits, its subscription asking again at once for every record it held,
so the other members take its leases; systemd starts the unit again five
seconds later (`Restart=on-failure`). The exit is bounded: a part that
fails starts a 40 s clock (`service.FailStop`), and if the process has not
exited by then, another part wedged as well, it logs

```
service: the process had not stopped 40s after its failure (service: auditor: ...); exiting
```

and exits with code 1 all the same, at most a second later
(`service.failStopLogWait`) if that line cannot be written, its standard
error no longer draining. The Pub/Sub client also stops holding
a record after five minutes (`maxExtension` in
`fastpath/internal/settlelog`), a backstop behind the watchdog: a record
that lapses is delivered again, perhaps to the same member, and a member
skips what it has applied.

A member that restarts again and again, a call stuck each time, points
at Spanner from that node: compare with the other nodes'
lines, and take a dump before the next restart.

### A start that stalls

A process's start has three budgets, one after the other. First, before
the service runs, it reads its secrets (the envelope keys and the edge's
token), each read with a 15 s deadline, and makes its Spanner and Pub/Sub
clients, all of it watched for 15 s per secret read plus a minute
(`service.StartStall`), so reads that each nearly run out still fit: a read
that runs out of time fails the start with its error, and one deaf to its
deadline trips the watch, which logs `fastpath: the start stalled before
its parts began` and exits with code 1. Then it warms
the Spanner client's session: one read with a 2 min deadline
(`store.WarmSessionWait`), since it waits behind the client's own session
creations, watched for 2 min 15 s (`service.WarmStall`). Then its parts
start: the Spanner calls they make before they run (the ring row's join,
the first read of the members, the first read of the switch) each have a
15 s deadline (`service.StartDeadline`), and the parts' start as a whole
has a minute (`service.StartStall`). The edge starts first among the
parts, and the node takes its ring row only once its writes of the edge's
start lines have returned, and only if it comes to its ring join within a
quarter of the parts' `StartStall` (one `StartDeadline`), so the join and
the two reads after it have the other three; the edge's server also waits for them, under a `StartStall` of its own from when it begins to wait. A
process whose start stalls anywhere exits within the
sum of the five (the first budget, `WarmStall`, the parts' `StartStall`,
the edge's start lines' `StartStall` and `service.FailStop`, with a second
more if its standard error does not drain): under seven minutes for a
node's two or three secret reads. A stop is bounded by systemd's stop
timeout (`TimeoutStopSec`, 60 s, then `SIGKILL`): stop a node with
`systemctl`, not with a signal sent by hand. Without these bounds a stalled read held the start
for good: the auditor never started, and the edge, which serves before
the node's other parts, answered the balancer serving all the while. A
join or a read of the members that runs out of time fails the process,
which logs

```
fastpath: service: joining the ring as the process started: ...
```

(or `reading the members as the process started`, or `the Spanner
client's session` for the warming) and exits; systemd starts it again
five seconds later, with a Spanner client of its own. A call deaf to its
deadline trips a watchdog instead: a warming still under way past
`WarmStall` fails with `service: the Spanner client's session was not
warm within its limit`, a parts' start past `StartStall` with `service:
the process had not started within its limit`, as does a node with an
edge that comes to its ring join at or after a quarter of it (`(15s,
before the ring join)`), and either exits within `service.FailStop`, as above. A switch read that runs out
of time is logged and the node starts, admitting for no workspace until a
later read succeeds. A node that restarts again and again with one of these
Spanner lines points at Spanner from that node, as above, all but `the
process had not started within its limit`, which names a Spanner call's
deadline whatever held the start.

A node with `-region-range` that runs the auditor asks one thing of Pub/Sub
once its Spanner session is warm and before any of these: what its two
subscriptions read. Both questions together
have the 15 s of `service.StartDeadline`, inside the parts' `StartStall`. A node
that does not get the answer it needs logs

```
fastpath: service: asking what its subscriptions read as the process started: settlelog: ...
```

and exits before it serves anything or takes its ring row, and systemd starts it
again five seconds later. What stands after `settlelog:` says which it is:

- `... reads projects/.../topics/OTHER, not projects/.../topics/OWN`: the
  subscription was made on another topic. The node must not run with it, since it
  would leave its own region's records unread.
- `... reads ... in no order`: the settle log's subscription was made without
  message ordering, and an auditor books a lease's records in their order.
- `what ... reads: ... PermissionDenied`: the node's account may not ask. It
  needs `pubsub.subscriptions.get` on both of its subscriptions.
- `what ... reads: ... NotFound`: there is no subscription of that name.
- `what ... reads: ... DeadlineExceeded`: Pub/Sub did not answer in time.

A question deaf to its deadline trips the watch of the parts' start instead, and
the line is `the process had not started within its limit, a Spanner call's
deadline notwithstanding`. That line names Spanner whatever held the start: with
`-region-range` it can be Pub/Sub too. Compare with what a person's own login is
told, for the region's `auditor` and `stager` (in `us-central1` those are their
names; in any other region they end in its name, as `auditor-REGION`):

```bash
gcloud pubsub subscriptions describe SUBSCRIPTION --project=quill-cloud-proxy --format='yaml(name,topic,enableMessageOrdering)'
gcloud pubsub subscriptions get-iam-policy SUBSCRIPTION --project=quill-cloud-proxy
```

The auditor's has to print its own region's settle log and
`enableMessageOrdering: true`, the stager's its own region's record topic. **Do
not make a subscription again to mend it while its region has a lease that is
not closed**: the new one has only what is published from then on, and an
auditor can then close a lease without its charges
(`docs/design/fast-admission-regions.md`, section 5, point 3). Take the node back
to the settings that it last ran with, and mend the subscription in Terraform
once no lease of its region is left open.

The edge's start lines, and every line the process writes, go to its
standard error, which the journal reads. A journal that takes no writes
stalls the start lines before the node takes its ring row, and gives that
same `the process had not started within its limit`, whose own line may
then reach the journal late or not at all. So a node that restarts again
and again with that line, or with no `service:` line of its own, may be
held by Spanner or by its journal: compare its Spanner lines with the other
nodes', as above, and read the journal's state:

```bash
systemctl status fastpath --no-pager
systemctl status systemd-journald --no-pager
```

A write to a standard error whose reader has gone (`EPIPE`, as when the
journal's end of the stream is closed) ends the process by `SIGPIPE`,
which systemd counts as a clean stop and does not restart
(`Restart=on-failure`): once the journal takes writes again, start it with
`sudo systemctl start fastpath`.

### The auditor's own lines

On a node, the auditor's lines in its journal:

```bash
sudo journalctl -u fastpath --since '-1h' --no-pager | grep -E 'auditor:|stopped after'
```

- `auditor: spanner OP [of lease ID] failed: CLASS`, a Spanner call of
  the runtime, the ticker, the pending work or the stager that failed,
  where `CLASS` is the gRPC code (`DeadlineExceeded` is the 15 s deadline
  or Spanner's own, `Unavailable`, `Aborted`, ...), `local` for an explicit
  `store.LocalError` (the store's own request-local, lease-local, or
  batch-shape error), or `other` for unrecognized statusless errors
  (including non-local store errors and nil `GRPCStatus()`). On the auditor
  summary line's `failure_classes`, `malformed` also appears when
  `acceptCommitResults` rejects an `err == nil` result. At most one line a kind every 30 s; the next says
  how many more there were. The lines carry a lease ID at most, as the
  alerts do, never a workspace or the error's text.
- `auditor: a round of commits took 7.2s (3 commits; slow past 5s)`, a
  round slower than five seconds, at most every 30 s.
- `auditor: the drain of lease ID stops at a row it cannot apply: WHY`, with
  the `unappliable_record` alert.
- `auditor: refusing reap of lease ID: ...`, a hold past its time that the
  auditor leaves open because its stored snapshot is incomplete, or it has
  none and is not listed. `drain_overdue` follows.
- `auditor: omitting undecodable snapshot usage on reap of lease ID`, a reap
  made at the stored charge, whose full record has no usage or counts.
- `auditor: settle rows: written=N already=N unmarked=N quarantined=N untold=N
  refused=N usage_off_its_shard=N usage_unbooked=N`, what a sweep of the pending
  work did with the settles it came to (`-write-settles`), and no line for a sweep
  that left every one to Python: rows it wrote, rows it found written (a commit
  whose answer was lost, or another member's), rows that are Python's, settles
  it kept in `tr_lease_quarantine` (each one's `settle_quarantined` alert says
  why, but for those in `untold`), settles that wait for another sweep and are
  worked by themselves, since a write that they were in failed or was refused, or a
  read of theirs was, and in microdollars the key usage booked on shard 0 or
  nowhere because its shard has no row, and the part of it booked nowhere because
  the key has no row of counters at all (its settles are in the table as
  `usage_unbooked`, with their rows written). The first four are of settles that the
  sweep is finished with, each in one of them; one in `refused` is in none. One that is
  kept as `usage_unbooked` and comes again, since the answer of its commit was lost, is
  in `already`, and its alert is raised again.
- `auditor: settle rows refused: AUTHORIZATION lease_auth=ID error=CLASS`, a
  settle whose rows Spanner refuses when they are written or read by themselves
  (then with the lease's id alone), told again each hour: `FailedPrecondition` points at a table that is not as the release needs
  it, `OutOfRange` or `InvalidArgument` at a value of that settle's,
  `AlreadyExists` at a row of its that is there already. It waits in its pack
  and is tried in its turn: a sweep ends with a pack once 16 of its groups were
  refused; `pending_work_overdue` pages for as long. Any other
  failure, such as `NotFound` for a table or a column that is not there, says
  nothing of one settle and has the line of a failed Spanner call alone.
- `auditor: a staged record refused: LEASE_AUTH error=CLASS`, the same of a winner that
  has no rows to be written, such as a reap, and whose full record Spanner does not give.
- `auditor: publishing a pack's outcomes failed: CLASS`, an outcome that the
  `records` topic did not acknowledge: the pack's records wait for the next sweep.
- the watchdog's lines above.

### The auditor's minute summary line

Each auditor node emits one plain-text 34-field single-line summary per aligned
UTC minute to stderr via `log.Print` (`auditor.Tally.Line` in
`fastpath/internal/auditor/tally.go`, scheduled by `runAuditorTally` in
`fastpath/internal/service/service.go`), including completely quiet minutes
(`attempts=0`). `InitTally` anchors the minute sequence to process start before
either the runtime or tally goroutine begins. Each minute emits after
`auditorTallyGrace` (20 s, past the 15 s `StoreDeadline` plus 5 s skew margin).
The first (startup-partial) minute has `period_s` in `0..59`; full minutes have
`period_s=60`. On shutdown, `runAuditorTally` waits for `auditorDone` and calls
`FlushTally`, keeping `period_s=60` for any complete minute still inside its
20 s grace window and `period_s` in `0..59` for a partial startup or final
minute (without advancing the failure streak).

Because the line is plain text, Cloud Logging keeps it in `jsonPayload.MESSAGE`
with `labels.unit="fastpath.service"` (prefixed with Go's standard timestamp).
No exclusion in `infra/logging_sampling.tf` and no rule in the Ops Agent config
samples or drops it (checked by `tests/test_logging_sampling.py`). Every numeric
field is an exact integer (no floats), and no workspace ID, lease ID, raw error
text, or payload appears.

```text
fastpath auditor: window_end=%s period_s=%d rounds=%d attempts=%d successes=%d failures=%d skipped=%d failure_classes=%s stats_callbacks=%d stats_missing_callbacks=%d stats_nil=%d underestimates=%d late_attempts=%d late_total=%d in_flight=%d accepted_entries=%d committed_leases=%d refusals=%d malformed=%d pending_count=%d pending_bytes=%d oldest_delivery_age_ms=%d max_batch=%d max_batch_ms=%d max_round_ms=%d est_bytes_sum=%d est_bytes_max=%d est_mut_sum=%d est_mut_max=%d actual_mut_sum=%d actual_mut_max=%d shape_manifest_100=%d shape_charged_accounting=%d shape_return_heavy=%d
```

Read the lines for a node in bounded chunks (substitute `PROJECT`, `NODE`,
`CHUNK_START_UTC`, and `CHUNK_END_UTC` inside the single-quoted filter):

```bash
gcloud logging read \
  'logName="projects/PROJECT/logs/fastpath_journal" AND labels."unit"="fastpath.service" AND labels."compute.googleapis.com/resource_name"="NODE" AND jsonPayload.MESSAGE:"fastpath auditor: window_end=" AND timestamp>="CHUNK_START_UTC" AND timestamp<"CHUNK_END_UTC"' \
  --project=$PROJECT --limit=200 --format='table(insertId,timestamp,jsonPayload.MESSAGE)'
```

Attempts with a commit timestamp bucket by `minuteEnd(commitTs)` (exclusive UTC
minute end), malformed results included; the rest, failed and skipped, bucket by
`minuteEnd(clock)`. An
attempt finishing for a bucket at or before `lastEmittedEnd` is routed whole
(never split or dropped) into `lastEmittedEnd + 1m` and increments both
`late_attempts` and `late_total`.

Per-line invariants (checked by the one-node canary gate in
`fastpath-deploy.md`):

- `attempts == successes + failures + skipped` (`attempts` counts entries into
  `runCommit`; actual `Store.Commit` invocations are `attempts - skipped`, and
  each invocation may issue multiple Spanner RPCs via internal client retries).
- `sum(failure_classes) == failures` (`none` when `failures == 0`, else sorted
  comma-separated `Class:count` with no spaces).
- `accepted_entries == committed_leases + refusals + malformed` (across
  `err == nil` calls to `acceptCommitResults`).
- `stats_callbacks == successes` whenever `stats_missing_callbacks == 0` and no
  duplicate callback fired.
- `est_bytes_max <= est_bytes_sum <= attempts * est_bytes_max`.
- `late_attempts >= 0` and `in_flight >= 0`.
- `late_total` is cumulative since process start and never resets:
  `L_0.late_total == L_0.late_attempts`, and
  `L_k.late_total == L_{k-1}.late_total + L_k.late_attempts`, or more across a
  line missing after `DECISION_UTC`.

Note that `-max-outstanding`, 1,000 unless it is set, bounds only
unacknowledged, unexpired messages inside the Pub/Sub client; once `maxExtension` (5 m) lapses while retained,
retained deliveries are bounded only by time and memory and are monitored via
`pending_count`, `pending_bytes`, and `oldest_delivery_age_ms`.

| Field | Kind | Meaning | How the canary gate reads it (`fastpath-deploy.md`) |
|---|---|---|---|
| `window_end` | Timestamp (RFC3339 UTC) | Exclusive end boundary of the 1-minute bucket. | Deduplicate overlapping retries by `insertId`, sort by `window_end`, and require every 1-minute step from `L_0` through `DECISION_UTC` exactly once. Each 10-minute bucket `bucket_end_j` owns `bucket_end_j - 9m .. bucket_end_j`. |
| `period_s` | Integer (`0..60`) | Whole seconds covered by the bucket (`0..59` for startup or shutdown partial; `60` for full minutes). | Require `L_0.period_s` in `0..59` and `period_s == 60` on every line after `L_0` through `DECISION_UTC` (including all 10 lines of each bucket). |
| `rounds` | Counter (sum) | `Runtime.round` calls recorded in the minute. | Diagnostic activity count; quiet minutes still emit `rounds > 0` when the loop ticks. |
| `attempts` | Counter (sum) | Entries into `runCommit` (primary, solo fallback, and `stopAtGap`), including `skipped`. | Checked against `successes + failures + skipped`; summed per 10-minute bucket to compute `node_invocations = node_attempts - node_skipped`, which must equal Spanner's `attempt_count - commit_retry_count`, apart from one commit under way at a bucket's edge (step 6). |
| `successes` | Counter (sum) | `err == nil` commits with `malformed == 0`. | Checked against `attempts` and `stats_callbacks`; summed as `node_successes`, and requiring `sum(node_successes) >= 1`. |
| `failures` | Counter (sum) | Commits returning `err != nil`, plus `err == nil` commits with `malformed > 0`. | Must be `0` across `L_0..DECISION_UTC` (and any later line returned before `COLLECT_UTC`). |
| `skipped` | Counter (sum) | `runCommit` entries skipped because `ctx.Err() != nil` before calling `Store.Commit`. | Subtracted from `attempts` for `node_invocations`; must be `0` across `L_0..DECISION_UTC`. |
| `failure_classes` | String (`none` or `Class:count,...`) | Failure counts by `errorClass(err)` (or `malformed`), sorted with no spaces. | Counts must sum to `failures`; must be `none` when `failures == 0`. |
| `stats_callbacks` | Counter (sum) | `WithCommitStatSink` callback invocations on clean (`malformed == 0`) commits. | Must equal `successes` on every line (detects missing or duplicate callbacks). |
| `stats_missing_callbacks` | Counter (sum) | Clean commits where no stats callback fired (`statsCalls == 0`). | Must be `0` on every line. |
| `stats_nil` | Counter (sum) | Clean single-callback commits whose `CommitStats` was nil (`!StatsPresent`). | Must be `0` on every line (and forces a hold if a post-cutoff late attempt lands with nil stats). |
| `underestimates` | Counter (sum) | Clean single-callback commits with `StatsPresent` and `ActualMutations > EstMutations`. | Must be `0` on every line from `L_0` through `DECISION_UTC` (and any later line before `COLLECT_UTC`). |
| `late_attempts` | Counter (sum) | Attempts routed into this bucket because their target `window_end <= lastEmittedEnd`. | Must be `>= 0` and consistent with `late_total` increments. |
| `late_total` | Cumulative (do not sum) | Cumulative `late_attempts` since process start (never reset). | Check monotonicity on every line; must be `0` on `CUTOFF_UTC` and `DECISION_UTC`. |
| `in_flight` | Gauge (do not sum) | Attempts inside `runCommit` (between `beginAttempt` and `recordAttempt`) at emission. | Must be `>= 0` on every line; selects `CUTOFF_UTC` (first line `>= END_UTC + 1m` with `in_flight == 0`); must also be `0` on `DECISION_UTC` (else hold and advance `DECISION_UTC`). |
| `accepted_entries` | Counter (sum) | Total `len(reqs)` processed by `acceptCommitResults` on `err == nil` commits. | Must equal `committed_leases + refusals + malformed`. |
| `committed_leases` | Counter (sum) | Lease entries accepted as committed by `acceptCommitResults`. | Checked in the `accepted_entries` identity. |
| `refusals` | Counter (sum) | Lease entries returning one of the 5 recognized conditional refusals (`RefusedVersion`, `RefusedClosed`, `RefusedGap`, `RefusedBoundary`, `RefusedTooOld`) with zero/empty result fields. | Checked in `accepted_entries`; any unexplained `refusals > 0` stops the gate, and the evaluator holds on every one. |
| `malformed` | Counter (sum) | Lease entries rejected as malformed by `acceptCommitResults` (also turns the attempt into `failures += 1`, `failure_classes` `malformed`; wrong cardinality or zero commit timestamp drops the entire batch, whereas a malformed individual entry drops only that lease while valid siblings still commit and acknowledge). | Must be `0` on every line across `L_0..DECISION_UTC`. |
| `pending_count` | Gauge (do not sum) | Retained unacknowledged deliveries across `rt.leases` at emit time. | Monotonic growth across the observation stops the gate (liveness regression). |
| `pending_bytes` | Gauge (do not sum) | Total payload bytes of retained unacknowledged deliveries at emit time. | Monotonic growth across the observation stops the gate. |
| `oldest_delivery_age_ms` | Gauge (do not sum) | Age in ms of the oldest retained unacknowledged delivery at emit time (`0` when empty). | Monotonic growth across the observation stops the gate. |
| `max_batch` | Max (do not sum) | Largest `len(reqs)` attempted in the minute. | Diagnostic context (for batch sizing up to `MaxBatch = 100`). |
| `max_batch_ms` | Max (do not sum) | Longest single `Store.Commit` duration in ms in the minute. | Diagnostic context (compare against 15 s `StoreDeadline` and ~45 s with rollback). |
| `max_round_ms` | Max (do not sum) | Longest `Runtime.round` duration in ms in the minute (accumulated across rounds, not overwritten). | Diagnostic context for multi-batch rounds. |
| `est_bytes_sum` | Counter (sum, clamped at `MaxInt64`) | Sum of `EstBytes` across clean single-callback committed transactions. | Summed per 10-minute bucket as `node_est_bytes_sum`; gate checks unrounded `avg_bytes` times `attempt_count`, and times `node_successes`, against it (step 6, also for two buckets reconciled together). |
| `est_bytes_max` | Max (do not sum) | Maximum per-transaction `EstBytes` in the minute. | Diagnostic context (compare against `MaxCommitBytes`); on a bucket's last line, it bounds the estimate that a commit under way at that edge took from the bucket (step 6). |
| `est_mut_sum` | Counter (sum, clamped at `MaxInt64`) | Sum of `EstMutations` across clean single-callback committed transactions. | Diagnostic context beside `actual_mut_sum`. |
| `est_mut_max` | Max (do not sum) | Maximum per-transaction `EstMutations` in the minute. | Diagnostic context (compare against `MaxCommitMutations`). |
| `actual_mut_sum` | Counter (sum, clamped at `MaxInt64`) | Sum of `CommitStats.MutationCount` across clean single-callback commits with `StatsPresent`. | Diagnostic context beside `est_mut_sum`. |
| `actual_mut_max` | Max (do not sum) | Maximum per-transaction `CommitStats.MutationCount` in the minute. | Diagnostic context beside `est_mut_max`. |
| `shape_manifest_100` | Counter (sum) | Clean single-callback commits where a committed lease with `HoldsListedSeq != nil` wrote `>= 100` holds (`MaxManifestHolds >= 100`). | Informational only; does **not** gate rollout. Record `"not observed"` unless organically `>= 1` inside reconciled buckets. |
| `shape_charged_accounting` | Counter (sum) | Clean single-callback commits with at least one winner carrying `Charge > 0` across committed leases (`ChargedWinners >= 1`). | Summed only inside reconciled buckets `B_1..B_K`; required live-gate shape (`>= 1`, or extend up to 60 m and record `"not observed"`). |
| `shape_return_heavy` | Counter (sum) | Clean single-callback commits with at least 5 executed positive return ops that actually released money in the winning callback, counted once per op even across multiple donors (`ExecutedReturns >= 5`). | Summed only inside reconciled buckets `B_1..B_K`; required live-gate shape (`>= 1`, or extend up to 60 m and record `"not observed"`). |

Right after each `fastpath auditor:` line (including quiet minutes and the
final `FlushTally` flush at shutdown), the auditor emits a sibling line:

```text
fastpath drain_settle_seq: window_end=%s period_s=%d seq_0=%d seq_1=%d seq_2_9=%d seq_10p=%d
```

It counts winning drain-log settles whose commit the auditor accepted for
leases that no living owner holds (killed or handed-off leases), grouped before
the hold is dropped by each hold's last gateway heartbeat sequence class: `0`
(including absent or negative), `1`, `2` to `9`, and `10` and over. Its prefix
omits `auditor` so `fastpath auditor:` prefix filters and the 34-field canary
gate parser do not match it. Winning settles decided by a living owner (direct
settles and drain-log settles it adopts) whose publication the owner saw
acknowledged are counted instead in the four fields appended at the end of the
owner's minute line (`fastpath owner:`): `settle_seq_0`, `settle_seq_1`,
`settle_seq_2_9`, and `settle_seq_10p`, using the same four sequence classes
before the hold is dropped. A settle whose record was stored but whose
acknowledgement the owner never saw before its lease ended is counted on
neither line, so the two lines together can be short of the winners and are
never over. For second-marked streams (`lease_mark = 'settle,hb'`, step 12),
`leased_wire` records `seq=lease` because heartbeats are not written to the
row, so `fastpath owner:` and `fastpath drain_settle_seq:` are the sole
heartbeat sequence counts for those streams.

### A goroutine dump of a hung node

Each node serves its goroutines' stacks on the loopback interface alone,
at `127.0.0.1:6060` (`-debug-address`; `fastpath/internal/service/debug.go`),
so a hang can be read while it hangs, without a restart. On the node:

```bash
curl -sS http://127.0.0.1:6060/debug/goroutines > /tmp/fastpath-goroutines-$(date -u +%Y%m%dT%H%M%SZ).txt
```

Take two a minute apart. The dump is every goroutine's full stack, as a
SIGQUIT would print it, but the process keeps running. Read it for:

- the commit loop: a goroutine in `auditor.(*Runtime).round` and
  `commitAll`; the frames under it say what it waits on, and the header's
  `[select, 37 minutes]` how long. A Spanner call waiting outside any RPC
  attempt, as on 2026-10-26, shows Spanner's session pool or gRPC's
  transport (`cloud.google.com/go/spanner`, `google.golang.org/grpc`)
  under it.
- handlers: goroutines in `auditor.(*Runtime).handle`, many of them
  blocked on a lease's lock (`sync.(*Mutex).Lock`) behind a round that
  holds it.
- the other parts: `auditor.(*Ticker).round`, `auditor.(*Pending).sweep`,
  `auditor.(*Stager).Handle`.

The stacks carry function names and argument words: strings and bodies
appear as pointers and lengths, but a value passed by value, such as a
fixed-size identifier, can appear in them. Treat a dump as sensitive: keep
it on the node or in the incident's private notes, never in a public
issue.

## Exercising the alert path

W7 asks for the alerts to fire once on an injected fault. On a node, a line
in the journal in the service's own form reaches its policy the way a real
alert does. The kind `other` is the one to use, since the service gives it
to an alert of no kind it knows:

```bash
echo '<3>{"message":"fastpath alert: an exercise of the alert path","subject":"exercise","logging.googleapis.com/labels":{"fastpath_alert":"other"}}' \
  | systemd-cat -t fastpath-exercise
```

An incident of **TR Fast path: other** opens within a few minutes and
closes on its own half an hour later. Every kind's policy is the same but
for its kind (`fastpath_alert_kinds` in the Terraform).

The lag policies fire once a subscription's oldest message has stayed
past their threshold (ten minutes for the stager and the archives, one hour
and seven days for the stager and the records archive, two minutes for the
auditor), which production does not stage on purpose. Their filters
read the same metric, and are checked instead against the series it
has, one per subscription, from an operator's machine:

```bash
curl -sS -G -H "Authorization: Bearer $(gcloud auth print-access-token)" \
  https://monitoring.googleapis.com/v3/projects/quill-cloud-proxy/timeSeries \
  --data-urlencode 'filter=resource.type = "pubsub_subscription" AND metric.type = "pubsub.googleapis.com/subscription/oldest_unacked_message_age" AND resource.labels.subscription_id = one_of("auditor", "stager", "settle-log-archive", "records-archive")' \
  --data-urlencode "interval.startTime=$(python3 -c 'import datetime as d; print((d.datetime.now(d.timezone.utc) - d.timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ"))')" \
  --data-urlencode "interval.endTime=$(python3 -c 'import datetime as d; print(d.datetime.now(d.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))')" \
  | grep -o '"subscription_id": "[^"]*"' | sort -u
```

Four lines, one per subscription, show the filter selects them all (seen
2026-10-16, each at zero). us-east4's four, with `-us-east4` at the end of each
name, are asked the same way.

Verifying the deployed 31-day retentions (`records`, `stager`,
`records-archive`) and the deployed one-hour and seven-day alert policies in
GCP (`docs/design/fast-admission-terminals.md` section 8.1, "The calendar")
remains outstanding until Terraform is applied;
`tests/test_fastpath_alerts.py` checks only the Terraform configuration in
the repository.

The auditor's no-acks policy is a PromQL query (`fastpath_auditor_no_acks`
in the Terraform). Once applied, it is checked the same way, in two queries.
Its first half alone returns each region's auditor that had messages waiting at
every reading of the last five minutes: one reading of zero among them, and it
is left out, though messages wait now. The whole query leaves out each auditor
for which Cloud Monitoring reports an acknowledgement in those minutes. One
whose acknowledgements it does not report stays in the answer while messages
wait, whatever the reason for that. The names are by region: one that
acknowledges says nothing of the other.

```bash
q='min_over_time(pubsub_googleapis_com:subscription_num_undelivered_messages{monitored_resource="pubsub_subscription",subscription_id=~"auditor|auditor-us-east4"}[5m]) > 0'
curl -sS -G -H "Authorization: Bearer $(gcloud auth print-access-token)" \
  https://monitoring.googleapis.com/v1/projects/quill-cloud-proxy/location/global/prometheus/api/v1/query \
  --data-urlencode "query=$q"
```

The whole query, asked by the same `curl`:

```bash
q='min_over_time(pubsub_googleapis_com:subscription_num_undelivered_messages{monitored_resource="pubsub_subscription",subscription_id=~"auditor|auditor-us-east4"}[5m]) > 0
unless on (subscription_id)
sum by (subscription_id) (rate(pubsub_googleapis_com:subscription_ack_message_count{monitored_resource="pubsub_subscription",subscription_id=~"auditor|auditor-us-east4"}[5m])) > 0'
```
