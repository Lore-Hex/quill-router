# Turning the edge's decide path on for a workspace (stage I2)

Stage I2 of `docs/design/fast-admission-e2-decide.md` (§11): the Go edge
answers a workspace's authorizes itself, writes the two rows Python's
leased path writes, and passes everything else to Python unchanged (§1).
A request is decided only when three things say so at once: the node's
flag `-edge-decide` (`fastpath/cmd/fastpath/main.go`, false by default),
which the edge's handler runs the decide path under at all
(`fastpath/internal/edge/edge.go`, `ServeHTTP`; without it `Decide` runs
for the shadow alone); then, in `Decide`'s order (`decide.go`; §3), the
edge policy Python publishes, whose pilot set must name the workspace
(decision 11: `fastpath_pilot_enabled`, `fastpath_pilot_workspaces`,
`fastpath_pilot_regions` and `records_durable`, rendered from
`scripts/deploy/rollout.sh`'s `TR_FASTPATH_PILOT_*`; or, once Python
publishes it, all mode, every workspace but `fastpath_pilot_exclude`), and
a row of `tr_fastpath_edge_decide` for the workspace, cloud and region that
says `decide`, or with none of its own the wildcard row `*` of that cloud
and region (§9, decision 10; `docs/design/fast-admission-widening.md`
§6.1), checked last of the gates so that the shadow compares a complete
decision for a workspace not yet deciding. Beside the row, the node's copy
of the switch must enable the workspace (`workspace.not_enabled`, below). A request
naming a `cache_affinity_key` is decided like any other, in the cold
order (the design's §1 item 5: Python's affinity sessions live in each
Cloud Run instance's memory and almost never warm across instances, so
the cold order is what another instance answers; only a rare warm
session changes, a prompt cache miss, never a wrong answer). Everything
else passes with a §3 reason, counted. The edge sees only the share of the enclaves' authorizes
the control balancer's route sends it (`fastpath_edge_route_weight`,
`infra/fastpath_edge_backend.tf`): the rest go to Python directly and the
decide path never sees them. Nothing of I1 is undone: the decide path
answers before the shadow attaches (`edge.go`, `ServeHTTP`), so the shadow
goes on following the requests the decide path passes, within its bounds
(`shadow_full.go`, `beginFull`: a request past its byte budget, or with
every one of its jobs busy, is counted `dropped` and not compared), and an
answered request is the decide path's alone.

Throughout, `DB` is
`projects/quill-cloud-proxy/instances/trusted-router-nam6/databases/trusted-router`
and `fastpathctl` is `/opt/fastpath/fastpathctl` on a node (`gcloud compute
ssh tr-fastpath-17 --zone=us-central1-a --project=quill-cloud-proxy
--tunnel-through-iap`, as `fastpath-alerts.md` reaches one).

## Before anything

1. **The sample gate is green**, read from the shadow's lines of the
   current release's soak (§11 "I2 gates"; `fastpath-watch.md`, "The
   edge's decide counts"):

   ```bash
   fastpathwatch edge -project quill-cloud-proxy -since SOAK_START
   ```

   `SOAK_START`, RFC 3339, is the start of the sample: the counts from
   before a node re-pin or a route weight change are kept apart and do not
   count, and since each count line carries the minute before its
   timestamp, it is the latest, over the nodes, of the first count line
   that is a full period after the node's last change (its restart onto
   the release, or the weight's apply), found from the lines' timestamps
   per node (`fastpath-watch.md`, "The edge's decide counts"). In the
   report: `periods` counting one line a minute for every node over the
   span;
   on a release with G15c, the I3 gate (`fastpath-watch.md`, the `i3`
   figures; `fast-admission-e2-g15-async.md` §6.2) over at least 24
   hours, which takes the place of `i2.comparable` at least 3,000 (the
   contract's "With G15c pinned, I3's gate is I2's"); before G15c,
   `i2.comparable` at least 3,000 over at least 24 hours; either way
   `i2.agree_full_ratio` at least 0.995 (on G15c it counts sync and
   async-v1 comparisons alike, so every `i2.differ_by_field` explained is
   what holds the sync requests to the bar) with every `i2.differ_by_field`
   explained; `i2.differ_estimate`, `i2.row_idempotency_fingerprint` and
   `i2.fields_other` zero; `i2.would_admit_python_refused` zero beyond
   key-revocation lag (decision 17); `i2.cohort_by_class` accounted for;
   `i2.stale_rate` recorded. The span's distinct digests, at least three
   `policy=` and two `snapshot=` among the lines with comparable requests,
   are counted from the shadow's lines themselves (`fastpath-watch.md`
   gives the read): the report sums over them and does not print them.
2. **Both nodes run the pinned release and a startup script that reads
   the attribute.** The pinned release (`infra/fastpath.tf`,
   `fastpath_release`) takes `-edge-decide`: `tests/test_fastpath_p1.py`
   holds the script's flags to the pinned command, and a release that
   does not take a flag refuses it and the node stays stopped
   (`fastpath-deploy.md`, "A flag the unit passes"). A node keeps the
   startup script it was created with (`ignore_changes` in
   `infra/fastpath.tf`), so which script a node runs is read from the
   instance:

   ```bash
   gcloud compute instances describe NODE --zone=ZONE --project=quill-cloud-proxy \
     --format='value(metadata.startup-script)' | grep -c 'attribute fastpath-edge-decide)'
   ```

   `1` on each node. `0` is a node from before the script read the
   attribute: it carries the attribute and passes nothing, and the script
   reaches the fleet as every script change does (`fastpath-deploy.md`,
   "Turning the edge on"): a node added under a new name, which starts
   first, then the old one marked leaving, drained, out of the edge
   backend one apply before its removal, and removed; one at a time, the
   other serving. That is done, and the release each node runs read from
   its process ("Taking a pinned release"), before any step below.
3. **Python's side**, on the serving revision: `TR_EDGE_POLICY_PUBLISH_ENABLED=true`
   (I1), `TR_FASTPATH_PILOT_ENABLED=true` and the workspace one the pilot
   covers: since the widening's WS2 (2026-11-09) `TR_FASTPATH_PILOT_ALL=true`
   in `rollout.sh`, so every workspace but those on
   `TR_FASTPATH_PILOT_EXCLUDE` (`scripts/deploy/fastpath_lists.sh`), with
   `TR_FASTPATH_PILOT_WORKSPACES` empty; out of all mode, the workspace in
   that explicit set. A workspace the policy does not cover passes
   `policy.not_pilot_workspace`: before any key is read when the policy
   covers nobody (the explicit set empty out of all mode), and otherwise
   once its key and workspace facts are read and eligible (§3;
   `decide.go`: `CoversAny` is checked before the key's cache, the
   workspace's own coverage in `policyPass` after the key's and the
   workspace's gates). In all mode a covered workspace with no decide row
   on, its own or the wildcard, passes with the row's reason (§2), as a
   pilot workspace did before. The workspace is enabled on the
   switch (`fastpathctl -database $DB enable WORKSPACE`, idempotent;
   `fastpath-p1.md`): for one the node's copy of the switch does not
   enable, a request whose decide row says on passes
   `workspace.not_enabled` before any admit (`fastpath/internal/edge/decide.go`,
   the front door's own copy read as a decision gate after the compose);
   `owner.off` (`decide_path.go`, `ownerPass`) is then only a front door
   whose copy changed between the two reads. Decide rows are
   us-central1 only until `rollout.sh` renders `settle_outbox_enabled`
   the same in every region (decision 11).
4. **The alerts are quiet** over the soak: no `TR Fast path` incident
   open, and the entries (`fastpath-alerts.md`, "First, for any alert")
   show no `edge_would_admit_python_refused` beyond revocation lag. The
   `edge_decide_*` kinds cannot have fired yet: only the decide path
   raises them.
5. **The way back is at hand**: a shell on a node with `DB` set and
   `fastpathctl decide off WORKSPACE` ready in it (below).

## 1. `decide off` first: the rule of decision 17

Before a node carries the flag, the first step of decision 17 is in place:
`fastpathctl decide off WORKSPACE` is the first step of any abuse pause or
key revocation for a workspace that decides, and `decide-off-all` is the
operator's immediate lever (`fastpath-turn-off.md`, "Turn the workspace
off"). The edge reads the key, the workspace and the policy from caches
(decision 17): a disabled, expired or rescoped key, a paused or
abuse-latched workspace, or a debt mark is honoured within 15 s, a
withdrawn digest within 60 s, and Python's own 401, 402, 403 or pause 503
on a request the edge passes evicts the key sooner (`decide_path.go`,
`evict`). The decide row is the lever the edge reads soonest.

What `decide off` does: one transaction per region writes the workspace's
row for the cloud and region with `decide` false and `changed_at` the
commit's timestamp (`fastpath/internal/store/decide.go`, `SetDecide`, an
`InsertOrUpdate`), every wildcard region in turn without `-region`; on exit
1 the regions before the failed one are written, so run it again. Undoing
a whole stop names each region: `decide on WORKSPACE -region R` (or `decide
delete WORKSPACE -region R -follow-wildcard`) for us-central1, us-east4,
europe-west4 and us-west1, since `on` and `delete` without `-region` touch
us-central1 alone; `decide-off-all` sets every row false in one statement,
rows kept (`DecideOffAll`). Each node with `-edge-decide` copies the whole table: a read begins every
5 s and is given 5 s (`fastpath/internal/edge/decide.go`, `DecideEvery`,
`decideCopy.run`), so a row turned off is seen by a node within 10 s of the
commit when its reads succeed. A node whose read fails keeps its last copy,
deciding as that copy said, until the copy is 15 s old (three intervals,
`DecideView.decides`), and then decides nothing (`cache.decide`); so a row
turned off is honoured within 10 s, or by the time the copy a node holds is
15 s old, whichever a node's reads give.
The row touches neither the switch nor the leases: what the edge admitted
settles as before.

**The wildcard row** (`docs/design/fast-admission-widening.md` §6). The
row `('*', gcp, R)`, one per region R (us-central1, and from 2026-11-15
us-east4, europe-west4 and us-west1), decides for every workspace with no row of its
own for that cloud and region; a workspace's own row, on or off, wins
over it, so `decide off WORKSPACE` writes an override that holds under the
wildcard, and `decide on WORKSPACE` decides with the wildcard off. With no
wildcard row the table means what it meant before. The node's copy keeps
every row, off ones too (`decideCopy.run`); the decision for a workspace is
its own row, else the wildcard's, else off (`DecideView.decides`,
`store.EffectiveDecide`). `*` is never a workspace's id: `fastpathctl`
takes ids beginning with a letter or digit, so `decide on|off|status`
refuse it, and the wildcard has commands of its own:

```bash
fastpathctl -database $DB decide wildcard on|off|status [-cloud gcp] [-region us-central1]
```

`on` and `off` take `-region` `us-central1`, `us-east4`, `europe-west4` or
`us-west1`, each its own row; the region is the request's (`gwauth.ChooseRegion`), not the
node's, which stays us-central1. Any other cloud or region exits 2. Without
`-region`, `decide off WORKSPACE`, `decide wildcard off` and both statuses
cover all four regions (the stop is whole, status the worst case); `on`
without `-region` names us-central1 alone.

`decide wildcard status` exits 3 while the wildcard row is on and 0 while
it is off or absent. The row is written only once `fastpathwatch edge`
shows every node on a release that reads it (widening §6.3): a node from
before reads `*` as a workspace's id, which no request carries, so it
decides nobody new, and needs nothing for a rollback.

Start from a table that says nobody decides, and prove it:

```bash
fastpathctl -database $DB decide-off-all
fastpathctl -database $DB decide status WORKSPACE
```

`decide-off-all` answers `{"rows_turned_off":N,"at":...}`, `N` the rows it
found on (0 for a table all off already), the wildcard's among them; every
row it turned off keeps `at` as its `changed_at`. `decide status` reports
the effective answer for the workspace in that cloud and region, by its own
row or the wildcard: it exits 0 while the workspace does not decide there
and 3 while it does (`fastpath/cmd/fastpathctl/main.go`, `notDone`), with
`via` (`own`, `wildcard` or `none`: which row the answer came from), the
wildcard row of that cloud and region under `wildcard` (null for none), and
every row of the workspace's own beside, under `rows`. `"found": false`
says the workspace has no row of its own for the cloud and region asked
about, not that it decides nowhere: under an on wildcard it decides (exit
3, `via` `wildcard`), and a row of another cloud or region is listed under
`rows` and may say on. Read them; `decide-off-all` turns every row off
whatever its key.

The way back from `decide-off-all` is exact, and nobody reconstructs who
was on:

```bash
fastpathctl -database $DB decide-restore -at AT
```

with `AT` the `at` `decide-off-all` printed, as printed. It turns back on
exactly the rows whose `changed_at` is `AT` and are off, and answers
`{"rows_turned_on":N,"restored":AT,"at":...}`; an off override set before
the kill keeps its own `changed_at` and stays off, and a row turned off
again after it keeps its later one. It exits 3 when no row matched (a
mistyped `AT`, or a restore already done: restored rows take the restore's
commit timestamp).

`decide delete WORKSPACE [-cloud gcp] [-region us-central1]` removes the
workspace's own row there and only ever stops one deciding: under an on
wildcard it refuses, exit 2 and nothing written, to remove an off row,
since the workspace would then decide; `-follow-wildcard` removes it anyway.
An on row is removed always. Whenever the row removed leaves the workspace
deciding under an on wildcard, an off row with the flag or an on row, the
answer says `"follows_wildcard": true`. `decide
delete '*'` removes the wildcard row itself (`"wildcard": true`), so every
workspace without a row of its own stops deciding in that cloud and region;
`decide wildcard off` is the same stop and keeps the row for
`decide-restore`, which is why the way back below uses it. `decide wildcard
on` and `off` write only `gcp` in `us-central1`, `us-east4`, `europe-west4`
and `us-west1` (widening §4(c): the AWS and Azure planes stay out) and
refuse any other `-cloud` or `-region`, exit 2 and nothing written; `status` and `decide
delete '*'` take any.

## 2. The node attribute

`fastpath-edge-decide` is an instance attribute beside the snapshot's and
the policy's (`infra/fastpath.tf`, `local.fastpath_edge_snapshot`); the
startup script reads it (`infra/fastpath_node_startup.sh.tftpl`,
`attribute fastpath-edge-decide`), passes `-edge-decide` when it is `true`,
refuses it without the policy's URL and refuses any value but `true`,
`false` or none, as it does `fastpath-edge-decide-shadow`. The flag turns
the decide path on (`fastpath/internal/service/service.go`,
`cfg.Edge.Decide`: the key and workspace cache, the decide copy and the
rows' inserts, `edge.DecideConfig`). With the table all off, a request
that reaches the decide row (every gate before it passed, in `Decide`'s
order) passes `decide.off` while the node's copy is fresh and
`cache.decide` while it is unread or stale; every other request passes at
an earlier gate, as the shadow counted it. Below, "the row's reason" is
one of those two: `decide.off` or `cache.decide`. Nothing is answered, so nothing changes for traffic, and the
attribute goes on first and the row after.

1. Set it: `fastpath-edge-decide = "true"` in `local.fastpath_edge_snapshot`,
   a one-line change whose plan should read `0 to add, 2 to change, 0 to
   destroy` (the two instances' metadata, applied in place; read the plan
   before the apply). Merge and apply
   (workflow dispatch, `fastpath-deploy.md`).
2. Each node takes it in turn, the other serving, as the shadow was turned
   on (`fastpath-deploy.md`, "Turning the edge policy and the decide
   shadow on"): a metadata change reaches the unit only when the script
   writes it again. On the node:

   ```bash
   sudo systemctl kill -s USR1 fastpath
   ```

   then, from the other node, `fastpathctl -database $DB node ADDRESS`
   exiting 0 (leaving, no open lease), and from an operator's machine

   ```bash
   gcloud compute backend-services get-health tr-fastpath-edge-backend --global --project=quill-cloud-proxy
   ```

   reporting the node `UNHEALTHY`, then the authorize route's timeout,
   24 s, more. Then:

   ```bash
   sudo systemctl stop fastpath
   sudo google_metadata_script_runner startup
   ```

   The script writes the unit from the current metadata and starts it. A
   reset is not enough: at boot systemd starts the unit from disk with its
   old arguments, and the script leaves a running unit alone.
3. Read the running arguments from the process, and the binary it runs:

   ```bash
   tr '\0' '\n' < /proc/$(systemctl show -p MainPID --value fastpath)/cmdline | grep -x -- -edge-decide
   sudo sha256sum /proc/$(systemctl show fastpath -p MainPID --value)/exe /opt/fastpath/fastpath
   ```

   The first prints `-edge-decide`; the second's two sums are equal. Then,
   from the other node, `fastpathctl -database $DB node ADDRESS` says
   `"State": "serving"` and `"Live": true` at a new epoch, and
   `curl -sS -o /dev/null -w '%{http_code}\n' http://ADDRESS/owner/ping`
   answers `204`; the backend reports the node `HEALTHY` again before the
   other node is touched.
4. The decide path announces itself: at the end of its first period, a
   minute (`newDecider`, the default `every`), the node's journal carries
   its first count line, `fastpath edge decide: answered=0 ...
   passed={...}` (`decide_path.go`, `flush`, one a minute): the row's
   reason for the requests that reached the row (`decide.off` with the
   copy fresh, `cache.decide` for any that reached it before its first
   read), the rest at earlier gates:

   ```bash
   journalctl -u fastpath -n 500 | grep 'fastpath edge decide:'
   ```

   A node whose line does not come is not running the path: read the
   arguments again. `fastpathwatch edge` counts the line under
   `periods.NODE.decide`, one a minute.

From here the decide path's alerts are live (`fastpath-alerts.md`:
`edge_decide_unavailable`, `edge_decide_unavailable_sustained` and
`edge_decide_pass_slow`, which first fires at this stage, since only the
decide path counts passes).

## 3. The workspace enters the cohort

On a G15c release, `fastpath_edge_decide_async=true` goes out first,
through a Python deploy (`scripts/deploy/rollout.sh`;
`fast-admission-e2-g15-async.md` §6.2 step 4): it decides nothing while
no workspace's row is on, and without it a decided workspace's async-v1
requests keep passing `async.off`. Then the rows, below.

The policy is fetched with the internal token, and while no row is on
the switch changes nothing the edge counts: `async.off` is the decision
gate's reason only for a workspace whose row is on (`decide.go`, after
`DecideView.gate`), so with the rows off an async-v1 request counts
`decide.off` either way. Before the rows, read the setting from the
revision serving each control-plane region (`TR_CONTROL_PLANE_REGIONS` in
`scripts/deploy/_lib.sh`; a gateway-only region has no service), not
from the service's template, which can name a revision that serves no
traffic during a staged rollout or after a rollback:

```bash
for r in us-central1 us-east4 europe-west4 southamerica-east1; do
  rev=$(gcloud run services describe trusted-router --region=$r --project=quill-cloud-proxy \
    --format=json | python3 scripts/deploy/resolve_active_revision.py) || continue
  echo "$r $rev $(gcloud run revisions describe "$rev" --region=$r --project=quill-cloud-proxy \
    --format=json | python3 -c 'import json,sys; print([v.get("value") for v in json.load(sys.stdin)["spec"]["containers"][0]["env"] if v["name"]=="TR_FASTPATH_EDGE_DECIDE_ASYNC"])')"
done
```

Each line ends `['true']`. `resolve_active_revision.py` refuses a
service whose traffic is not on one revision; a region it refuses is read
again once the rollout ends. After `decide on` (below), the decide path's
`decide.by_name.passed` carries no `async.off`: that workspace's async-v1
requests are answered beside its sync ones. `async.off` there is an
instance still signing from the revision before, or a policy held from
before it, gone within 60 s.

An operator-owned workspace first, then the pilot workspace (§11). The
decide path sees only what the balancer sends the edge: an enclave's
`/internal/gateway/authorize` for a client's gateway request. The P1
synthetic workspace cannot be the first: it has no API key
(`fastpath-p1.md`, "What is done by hand, once"), and its load generator
calls a node's front door at `/v1/authorize` directly
(`fastpath/internal/frontdoor/http.go`, `Gateway.Authorize`), so none of
its requests reaches the edge. An operator-owned workspace serves as the
first only with an API key of its own, named in Python's pilot set, and
requests sent as a client sends them, through the public API with that
key, each an enclave's authorize behind it, of which the route sends the
edge its weighted share; nothing of the fast path's tooling sends such a
request for the operator (`loadgen` calls the front door, and the
synthetic monitor's key is passed, `policy.monitor_key`). Without one,
say so and put the pilot
workspace's row on: the first evidence is then the pilot's own traffic.

```bash
fastpathctl -database $DB decide on WORKSPACE -cloud gcp -region us-central1
```

`-cloud` and `-region` default to those (`fastpathctl`), before the command
or after the workspace; the region is the authorizations'
(`choose_region(body.region)`, decision 10), so a request of the
workspace whose region is another passes `decide.off` on reaching the
row with the copy fresh (`cache.decide` with it unread or stale, which
the gate checks before it looks the row up, `DecideView.gate`). It writes
one row,
`(WORKSPACE, gcp,
us-central1, true, changed_at)`, `changed_at` the commit's timestamp
(`store/decide.go`, `SetDecide`), and answers
`{"workspace":"WORKSPACE","cloud":"gcp","region":"us-central1","decide":true,"at":...}`.
`decide status WORKSPACE` now exits 3 with `"decide": true`,
`"found": true` and `"changed_at"` that instant.

Each node's copy takes the row at its next successful read: one begins
within 5 s and is given 5 s (`DecideEvery`, `decideCopy.run`), so within
10 s when its reads succeed, and not until they do when they fail (the
copy without the row is kept, then ages out at 15 s to all off). Nothing
reads a node's copy from outside, so the node is
seen to have taken it by what it does: `answered` on the next minute's
count line rises with the workspace's requests that the route sent that
node, that passed every gate, that the owner admitted and whose rows were
inserted, or read back and found ours (`decide_path.go`: `Inserted` and
`Landed` alone count it, `read_back` the latter), and those of its
requests that reach the row with a fresh copy, for the row's cloud and
region, no longer count `decide.off` (one whose region resolves
elsewhere still does: the lookup is by workspace, cloud and region,
`DecideView.gate`). If `answered` stays 0 while the workspace sends, the
line's `passed` by reason says where its requests went (an eligibility
gate, the admit: `owner.*` and `budget.spent`, or
the insert: `insert.*`), and `unavailable` with `unavailable_by_code`
counts those answered 503 for an insert of unknown outcome, which
neither `answered` nor `passed` counts:

```bash
gcloud logging read 'logName="projects/quill-cloud-proxy/logs/fastpath_journal" AND jsonPayload.MESSAGE:"fastpath edge decide:"' \
  --project=quill-cloud-proxy --freshness=10m --limit=20 \
  --format='table(timestamp,labels."compute.googleapis.com/resource_name",jsonPayload.MESSAGE)'
```

A node whose `answered` stays 0 while the workspace sends: `decide status`
for the row; the node's journal for `fastpath edge decide copy: read
failed` (`decideCopy.run`: the copy held ages out after 15 s, and a
request that reaches the row then passes `cache.decide`); the policy's
pilot set
(`policy.not_pilot_workspace`), the switch (`workspace.not_enabled`, or
rarely `owner.off`), and the rest of
§3 by the line's `passed` reasons, each the gate a request tripped. A
request Go answered carries Python's `timing` shape with `spanner_rpcs`
1, or 2 after a read-back (`decide_path.go`, `timing`; §6).

What the enclave sees: a 200 byte-compatible with Python's (§1), and, for
an insert whose outcome is not known, Python's exact 503 with
`Retry-After: 1`, the hold kept (decision 1): the enclave's retry finds
the row through Python's replay, or inserts (§8.4). Every refusal is
still Python's.

## 4. The first hour and the first day

The same reads after an hour and after a day, against the hour and the
day before `decide on` (the shadow's figures then, the decide path's now;
neither names a workspace):

```bash
fastpathwatch edge -project quill-cloud-proxy -since DECIDE_ON
```

with `DECIDE_ON` the `at` of `decide on`. The report is the fleet's: it
sums every node's lines, and no count names a workspace (the lines carry
no id), so with one workspace deciding its `answered` are that
workspace's and its `passed` are everyone's. The workspace's own
evidence is elsewhere: its row (`decide status`), and Python's rows for it,
which the edge wrote and Python settles (`fastpathctl status WORKSPACE`
and `audit`, below). Read, each against the line of §11 it answers to:

- `decide.counts.answered` and `read_back`: the requests Go answered;
  `read_back` counts the 200s answered from a row read back and found
  ours (a commit the client re-ran after losing the first answer, or an
  `AlreadyExists` of our own row, §8.4), a small share.
- `decide.counts.unavailable` and `i2.unavailable_by_code`: 0. An
  unavailable answer is an insert whose outcome the transaction's error
  does not prove and whose read-back found no row of ours
  (`fastpath/internal/store/gatewayauth.go`, `ClassifyInsert`, `Unknown`);
  the code is what the transaction returned, not a cause, and none of them
  says whether the commit applied. `deadline_exceeded` can be the insert's
  local 1.5 s deadline reached with the commit begun, or a deadline error
  the transaction itself returned sooner (the insert takes the
  transaction's result as it comes and keeps its code,
  `InsertLeasedAuthorization`, `errorCode`); the client retries
  `Unavailable`, `Aborted` and `ResourceExhausted` within the deadline, so
  failures that persist end there too, and the code alone establishes
  neither the cause nor whether the commit applied. `failed_precondition`
  can follow a re-sent commit Spanner no longer remembers, one that
  applied included, as well as a timestamp in the future; the
  reservation's `created_at` is the commit's own timestamp, so a clock
  ahead of Spanner's does not by itself produce it (`gatewayauth_test.go`,
  `TestAClockAheadOfTheCommitInserts`), and the node's clock is one thing
  to read, not what the code proves (`fastpath-alerts.md`). The enclave's
  retry finds the row through Python's replay if the commit applied, or
  inserts. One, from one node, is read and kept;
  `edge_decide_unavailable_sustained` is the way back, then the cause.
- `decide.counts.refunded` and `refund_failed`: a refund per pass after an
  admit (`insert.scope_taken`, `insert.failed`, `compose.refused`);
  `refund_failed` 0. A refund not sent ends with the lease, as Python's
  does.
- `decide.by_name.passed`, by §3 reason, over every authorize the edge
  read, whichever workspace's. Each request counts the first gate it
  tripped, in `Decide`'s order (`decide.go`): the path, the boot, the
  request's parse (`body.*`, `header.*`), the policy and snapshot caches,
  the policy's gates that need no key (`policy.pilot_off`,
  `policy.not_pilot_workspace` for an empty pilot set,
  `policy.pilot_region`), the key's cache and facts (`cache.key`,
  `key.*`), the workspace's (`workspace.*`, `cache.workspace`), the merged
  tags, then `policyPass` (`policy.not_pilot_workspace` for a workspace
  the set does not name, `policy.records_not_durable` and the rest), the
  models and the evaluator, the compose, then the decide row
  (`decide.off` for a request that passed everything before it while the
  copy was fresh, `cache.decide` while it was unread or stale). So a
  request of a workspace outside the pilot set counts
  `policy.not_pilot_workspace` before any key is read when the set is
  empty, and otherwise only when its key and workspace facts were fresh
  and eligible; and a pilot workspace's with no row on counts `decide.off`
  only when nothing earlier passed it, whether or not it names a
  `cache_affinity_key`. The decide path's `passed` is its own count, not
  the shadow's: a stale decide copy is a pass here where the shadow still
  compares the decision (`shadow_full.go`, `ForShadow`), so its shares
  are not the shadow's rates. Read it as counts: against
  the same node's lines of the hour before, and after a day against the
  day before; a reason that was absent and is not is the thing to
  explain. After the pipeline, from the decide path alone
  (`decide_path.go`): `inflight.key` when the lookup hash's in-flight
  count was at the policy's limit; `owner.unreachable` when no admitter
  was bound; `budget.spent` when the 1.5 s decide budget was spent before
  or during the admit; `owner.off`, `owner.busy`, `owner.invalid` and
  `owner.failed` by the front door's answer (`Off` is the switch, which
  the pipeline's `workspace.not_enabled` names first, so `owner.off` is
  only a copy that changed between the two reads);
  `compose.refused` when `Finish` refused; `insert.scope_taken` when the
  commit reported `AlreadyExists` and the one read-back found no
  authorization row under our id, or one naming another reservation
  (`gatewayauth.go`, `InsertLeasedAuthorization`), after which the edge
  refunds and passes to Python, the count establishing no
  idempotency-scope collision by itself; `insert.failed` when the commit
  was proven not applied. Each of the last group past the share the
  owner's load explains is a thing to explain.
- `decide.by_name.slow`: `at_edge` and `in_all` 0 (decision 12;
  `edge_decide_pass_slow`), but for a lone `at_edge.body` that raised no
  alert and that the alert's runbook row places outside the edge (either
  the node's CPU low that minute and the node answering its other calls
  of those seconds at their usual latency, or the same caller stalling
  through the other node too); one it cannot place counts like any
  `at_edge`.
  Each `at_edge` pass is also counted under the
  phase it spent the most time in (`at_edge.body`, `at_edge.boot`,
  `at_edge.decide`, `at_edge.admit`), which sum to `at_edge`; the alert's
  runbook row says what each means.
- The shadow's figures are now of the passes alone: a request Go answers
  never reaches it. With one pilot workspace deciding, `i2.comparable` can
  be 0 and `i2.agree_full_ratio` null, and that is the expected shape, not
  a failure. Where comparable requests remain (a pilot workspace's that
  reached the row with no row on, counted `decide.off` under the shadow's
  `decide=`, or `cache.decide` with the copy stale),
  `i2.agree_full_ratio` holds its gate (`i2.differ_affinity_warm` of its
  differs being Python's warm re-ranks, counted against it), and `i2.would_admit_python_refused`
  (beyond revocation lag), `i2.differ_estimate`,
  `i2.row_idempotency_fingerprint` and `i2.fields_other` are 0.
- `periods.NODE.decide`: one line a minute from each node; fewer is a node
  that was not running the path, or a minute lost.

And what became of the rows: Python settles, refunds, reaps and replays
Go's rows as its own (P3). After the hour, on the workspace:

```bash
fastpathctl -database $DB status WORKSPACE
fastpathctl -database $DB -funded CREDITS audit WORKSPACE
```

`audit` exits 0 when the workspace's rows keep what it checks
(`fastpathctl`, `audit`: `store.CheckIdentity`, `CheckWinners`,
`CheckBookedUsage`, `AuditSums`): per credit shard, reserved is the
remaining allocation of every open or draining lease's donors plus the
workspace's synchronous holds, each live lease's allocation and
consumption are its donors' sums, and the debt marks are as the signed
sum has them; within each lease's retained packs no
authorization is decided twice, and the packs' charges sum to what the
lease's row books; each shard's usage is not below what the leases still
there booked on it; and the credit rows sum to `CREDITS`. It reads the
leases' packs and rows, not the authorizations: it does not say that
every authorization the edge answered has a winner (a hold still open
has none yet), nor check an authorization across leases. `fastpath-p1.md`
runs it after every run. The balancer's gates of
`fastpath-deploy.md`, "Raising the edge route weight" (no `500`-class rows
on the edge backend beyond control's own, edge p50 within 1.2x and p99
within 1.5x control's) are read at the same two marks; a request Go
answers skips the hop to Python, so the edge's latency should fall, not
rise.

Any `TR Fast path` alert, or a figure off its line, is the way back, then
the cause.

## 5. Widening

One workspace, or one group, at a time, each with step 4's reads at an
hour and a day before the next; the pilot workspace after the operator's.
From WS3 of `docs/design/fast-admission-widening.md` (§8.2) the wildcard
row decides instead: `decide wildcard on` for `gcp`, `us-central1`, after
every node runs a release that reads it, then the include list's own on
rows deleted (`decide delete WORKSPACE`), so they decide under it. WS3r
turns on the wildcard of the enclave regions whose requests reach the
nodes, one at a time with step 4's reads an hour apart: `decide wildcard
on -region us-east4`, then `-region europe-west4`, then `-region
us-west1`; `decide wildcard off -region R` is that region's way back. The
decide path's count line then attributes each answer, the 200s and the
503s, to the row it came from (`decided_via={"own":N,"wildcard":M}`, the
design's `decided.via`), which `fastpathwatch edge` sums under
`decide.by_name.decided_via`; WS3's gate counts the `wildcard` ones. A
request whose decide row says on, by either, for a workspace the node's
copy of the switch does not enable passes `workspace.not_enabled`
(`decide.go`, after the compose, so the shadow still compares it) rather
than reaching the front door's `owner.off`. The shadow's per-node line
carries `distinct_keys`, the distinct API keys among its comparable
requests since the node's shadow started, at most 1000 and a number only,
and `distinct_keys_since`, when that set began (unix seconds, floored).
It is no period's count, so `fastpathwatch edge -since STEP_START` takes
the largest figure of the lines whose set began at or after `-since`
(`i2.distinct_keys`), never a sum, and counts the other lines, a set
begun before the step or a node too old to say, under
`i2.distinct_keys_excluded_lines`. A step's figure is its own traffic
only (widening §8.1): a node up since before the step carries keys from
before it, so while every line is excluded `distinct_keys` is 0 and the
bar cannot be read until a node's shadow restarts after the step's start
(the next node cycle, or a deploy).
The decide line carries its pass mix, counted beside `passed`, each pass
once, and after it the key cache's counts; neither changes anything the
edge answers or passes. `float_at={...}`
counts the `body.float` passes by where the first float is
(`gwauth/float_at.go`): `provider.max_price` (only a float inside a limit's
list or object: a limit itself is no `body.float`, the evaluator reads it
and passes a spelling it does not read under its own reason,
`evaluate.max_price.not_object`, `.option`, `.type`, `.negative`,
`.exponent` or `.digits`, in `passed`),
`provider.preferred_max_latency`, `provider.preferred_min_throughput`,
`provider.sort`, `provider.options`, `provider.other`, `trace`, `metadata`,
`tags`, `extra` (a member the schema does not declare, its name never
recorded), `declared.<field>` (a declared field such as `max_tokens`
written `64.0`) or `non_finite`. `passed_enabled={...}` counts the passes,
by reason, whose key belongs to a workspace the node's copy of the switch
enables, and `passed_unknown={...}` those whose workspace the node could
not tell (`enabled_unknown=N` is its sum); a pass in neither is of a
workspace the copy leaves off. The workspace is the pipeline's when it read
the key's facts, else what the key cache already holds for the body's
lookup hash, read with no fill and no use (`decider.attribute`). One
worker per node does that reading, handed each pass once its forward to
Python has returned, so no request or connection waits on it and a pass's
reason and its mix can fall in consecutive lines; with its queue (256)
full a mix is dropped and counted in `mix_dropped=N`. A pass Python
refuses (401, 402, 403, its pause 503) has its key read before the edge
evicts it. Its blind spot: the cache holds a key only once one of its
requests reached the key's facts on that node, so a workspace whose every
request fails a body or boot gate counts unknown, and so does a body the
edge did not read, cannot decode, or (when the strict parse did not read
the lookup hash) of 64 KiB or more, and a refused pass whose lookup hash
only a lenient read of the body finds, when the decide shadow evicts its
key before the worker reads it. Two more
skew it the other way: a lookup hash the cache last found naming no key is
counted not enabled even past the 5 s the cache trusts that answer, and a
switch copy older than three of its intervals enables no workspace, which
the edge cannot tell apart, so while the switch cannot be read
`passed_enabled` falls to 0 without `passed_unknown` rising.
`fastpathwatch edge` sums the three maps under `decide.by_name`, and
`enabled_unknown` and `mix_dropped` under `decide.counts`.
After the pass mix come the key cache's counts: `cache_miss={...}`, the
lookups that found the key's cache entry cold or stale, by why (`cold.new`
the key's first sighting on the node since its process started,
`cold.evicted` dropped by Python's refusal of the key or of a key of its
workspace, `cold.displaced` the size bound, `cold.negative` a lookup hash
with no key past its 5 s, `cold.read_failed` and `cold.read_timeout` a
first read that failed, `stale.idle` unused for more than a minute so not
refreshed, `stale.unrefreshed` in use but no refresh reached it,
`stale.read_failed` and `stale.read_timeout` its last read failed); with no
wait each is a `cache.key` pass, so the map says why those passed.
`cache_wait={...}` counts the read-through's waits (`-edge-decide-cache-wait`,
`fastpath-deploy.md`, "The decide cache's wait") by what they came to
(`filled`, `unfilled`, `timed_out`), and `cache_wait_ms_sum` and
`cache_wait_ms_max` their time; all are empty with the wait off.
Last, `provider_choice_dropped={...}` counts the 200s whose
`gateway.provider_choice` line (`provider-choice.md`) was not written:
`over_cap` past the node's cap, which admits 20 lines a second (a burst of
20), and `queue_full` when the line's writer, stalled on the log, had 40
waiting already (or the edge was stopping). The answer itself never waits
for the line. `{}` when none were dropped.
A row is per cloud and region: another region's row waits on `rollout.sh`
rendering `settle_outbox_enabled` the same in every region (decision 11)
and on the policy's `fastpath_pilot_regions` naming it. A workspace leaves
the cohort as it entered, `decide off`, and nothing else of it changes.

## 6. Windowed keys

Keys with a daily, weekly or monthly spend window (`tr_key_limit`) are
gated apart from the decide rows, by the setting
`fastpath_pilot_key_windows`, which the edge policy carries
(`docs/design/fast-admission-e2-key-windows.md` §5). Absent, which is off,
every windowed key passes `key.key_window` or `key.key_window_alert`, its
reason before windows joined the cohort; `alert` covers alert-only keys,
which Python never checks and the edge decides as uncapped ones; `enforce`
covers every windowed key. An enforcing key is admitted only after one
strong read of its `tr_key_limit` rows (at most 300 ms, inside the decide
budget) finds Python's check allowing it; any other verdict passes with its
`key_window.*` reason, and Python answers the 429 itself.

The shadow composes windowed keys under every setting, and for an enforcing
key reads its rows too, off the request path. Its line's `windows` map
counts the reads (`read.made`, `read.none` when its limiter or no reader
skipped one), their latency buckets, the verdicts, and how Python's
`RateLimit-Limit`, `-Remaining` and `-Reset` compared with Go's
(`window.agree`; `window.differ.limit`, `.remaining.<size>`, `.reset`,
`.window`; `window.reset_1s`, the two clocks; `window.same_inputs.agree` or
`.disagree` where both read the same limit and remaining). The classes:
Python's 429 `key_window_limit_exceeded` to a key the shadow did not read is
`window_unchecked`; to one it read and would admit, a race candidate when
the 429 names a window whose limit Go holds, with that limit, and a
`RateLimit-Remaining` below what Go's rows leave there. Every refusal of
what Go admits has that shape, a defect of Go's read included, so the
shadow re-reads the rows after Python's answer, within the same limiter,
at exactly the read timestamp Python's 429 names
(`X-TR-Key-Window-Read-Timestamp`, the snapshot its window check summed):
Go's remaining there equal to Python's is `window_race` (Go sums Python's
rows as Python does, so a settle landed between the two first reads;
counted, traced on a `window race` line, never paged one by one); any
other remaining, the critical `would_admit_python_refused` (Go read the
rows Python read and left another remaining, however busy the key); no
timestamp on the 429 or one that does not parse
(`race.unconfirmed.read_at_none`, `.read_at_malformed`: look for a Python
deploy without the header) or no re-read that settles it (limiter, failed
or late read, a timestamp past version retention, rows not the key's
shards, the window reset since), `window_race_unconfirmed`, which pages
too. Any other window refusal of
what Go admits is the would-admit outright. Go's `key_window.*` pass is
`python_answered_go_passed.key_window.*` against Python's 200 (benign) and
`passed.key_window.*` against its 429. `edge_window_race` alerts (not the
critical page) when the last hour's races pass 0.05% of the window reads
(at least 3), or one key races more than 3 times in an hour.

Before the setting moves, per §8.3, from `fastpathwatch edge`: a count
gate with no calendar minimum (Joseph's decision of 2026-10-30), 20,000
compared enforcing requests with zero disagreements: no
`window.same_inputs.disagree`, `window_race_ratio` at most 0.05%, no window
`would_admit_python_refused` (alert-only keys included) and no
`window_race_unconfirmed` left unexplained, `key_window.unread` under 0.1%,
and the window reads' latency buckets putting p99 under 50 ms. The setting
moves in `rollout.sh`, a Python deploy, `off` straight to `enforce`; the
`alert` stage is skipped, and the decide rows are untouched. `edge_decide_window_unread` (`fastpath-alerts.md`) watches the
reads once it is on.

## 7. Strict keys with no limit

A `budget_strict` key with no lifetime limit and no window is gated by the
setting `fastpath_pilot_strict_keys`, which the edge policy carries
(`docs/design/fast-admission-e2-strict-keys.md` §5). Absent, which is off,
every strict key passes `key.budget_strict` as before. `shadow` composes a
limitless strict key for the shadow and still passes it `key.budget_strict`;
`enforce` decides it as an uncapped key, with no key hold. A strict key with
any limit passes under every setting, as before. Under `enforce` a limitless
strict key whose `tr_key_limit` shard 0 the key's read found missing,
mirroring a limit, or not read passes `key.budget_strict_row.missing`,
`.limited` or `.unread`, one whose `usage_shard_count` is not 1 passes
`key.budget_strict_shards`, and Python answers it.

The shadow line's `strict` map counts the classes of these keys' decisions.
`fastpathwatch edge` gives `strict_compared`, `strict_agree_full`,
`strict_would_admit_python_refused` and `strict_python_busy`. Python's
strict-budget-busy 503 is `strict.python_busy`, never a page; any refusal of
what Go would admit is the critical `would_admit_python_refused`.

Before the setting moves from `shadow` to `enforce` (§6 of the design): 20,000
`strict_compared` with zero `strict_would_admit_python_refused`. It moves in
`rollout.sh`, a Python deploy, only once the edge release that reads the
member is pinned on both nodes. The gate was taken early on 2026-11-30
(design §6), and the setting is `enforce`.

## 8. Keys with a lifetime cap

A key with a lifetime cap that is not `budget_strict` is gated by the setting
`fastpath_pilot_soft_caps`, which the edge policy carries
(`docs/design/fast-admission-e2-soft-caps.md` §5).

**Off** (the member absent). Every capped key passes `key.key_cap` as
before, and its `tr_key_limit` rows are never read. Its decisions are the
ones of before. Two things do change on a node that runs this release, under
every setting, because a capped key is now in the cache's cohort:

- the cache reads and keeps warm the credit rows of the key's workspace: at
  most one strong read every 5 s for each such workspace on each node, while
  the key was used in the last minute;
- on a node with the read-through wait on (`-edge-decide-cache-wait`,
  100 ms where it is set), a capped key's request that finds the workspace's
  credit entry cold waits for one more strong read before it passes. If that
  wait times out it passes as `cache.key`, not `key.key_cap`.

**Shadow.** The edge still passes the key as `key.key_cap`. The shadow
composes its answer, reads the key's rows off the request path (at most five
checks a second a node, a bucket of their own) and compares.

**Enforce.** The edge reads the rows for each request (request tag
`fastpath-read-key-cap`) and answers, with no key hold, when every row has
room for ten of the request's holds and for what this node answered on the
key in the last five minutes on top. Otherwise Python answers, and the pass
says why:

| Pass | Meaning |
|---|---|
| `key_cap.near` | under ten holds of room: near the cap, or past it |
| `key_cap.busy` | ten holds of room, but not beside this node's own answers of the last five minutes, which may not have settled |
| `key_cap.untracked` | the node cannot say what it answered on the key lately: it started within the last five minutes, or its table of pending sums is full. The rows are not read. Expect it on every capped key for five minutes after an edge restart or deploy |
| `key_cap.unread` | the read failed or ran past its deadline: 300 ms, or what the request has left; or the edge has no reader (`edge_decide_cap_unread` tells of more than a few, `fastpath-alerts.md`) |
| `key_cap.rows` | rows missing, or not as Python's writers leave them |
| `key_cap.config_drift` | the cap changed since the edge read the key |
| `key_cap.overflow` | a sum left int64 |

A strict key with a cap passes `key.key_cap` under every setting.

The cap is not exact for a key the edge answers (design §4.5). One edge
process's answers that have not settled never exceed the room it read under
the cap when it last answered. Processes do not see each other, so a burst
can pass the cap by at most the largest room a process reads while the
burst lasts, once for each edge process. That room can be more than was
left when the burst began (Python's holds being refunded widen it), and is
never more than what is unspent under the cap. A request that runs longer
than five minutes, or whose charge is booked later than that (the drain
after an outage, a reaped stream's last snapshot), is outside that bound.
After an overshoot the key reads no room, the edge passes it, and Python
answers: 402 to a request whose estimate fits on none of the key's rows
(design §4.5).

The shadow line's `soft_cap` map counts the classes of these keys'
decisions and its `caps` map the checks. `fastpathwatch edge` gives
`soft_cap_compared`, `soft_cap_agree_full`,
`soft_cap_would_admit_python_refused`, `soft_cap_race`,
`soft_cap_race_unconfirmed`, `soft_cap_near`, `soft_cap_would_pass`,
`soft_cap_unchecked`, `soft_cap_reads`, `soft_cap_admits`,
`soft_cap_near_python_refused`, `soft_cap_near_python_refused_keys` and
`soft_cap_unread`.

When Go would admit and Python refuses the cap, the shadow reads the key's
rows once more. `cap_race` means the room Go read is gone: counted, not
paged. `would_admit_python_refused` (the rows still hold the request) and
`cap_race_unconfirmed` (no re-read, rows that are no longer the cap's, or a
reading the shadow does not know; the `caps` map's
`race.unconfirmed.<why>` says which) both page.

Each of the three writes one line to the node's log, which is where a race
is read:

```text
fastpath edge decide shadow cap race: class=... key=<first 8 characters of the key hash> hold=... room=... need=... reread_most=... reread_pooled=... why=...
```

`hold` is the request's estimate, `room` and `need` Go's first read, and
`reread_most` and `reread_pooled` the largest row room and the rows' rooms
together on the re-read (`none` where it gave no rooms). A confirmed race
shows both below the hold. A page carries the same figures. A node writes
at most 20 such lines a period.

Before the setting moves from `shadow` to `enforce` (§6 of the design), over
one span:

- 20,000 `soft_cap_admits`, with zero `soft_cap_would_admit_python_refused`
  and zero `soft_cap_race_unconfirmed`. An admit counts only where Python's
  own cap check answered the request: a 200 it authorized afresh, or a 402
  that names the cap;
- at least 100 `soft_cap_near_python_refused` across at least 10 keys
  (`soft_cap_near_python_refused_keys`): Python's cap refusals seen on
  requests the shadow checked. Without them the zero above proves nothing,
  and one spent key retried would reach 100 alone;
- every `soft_cap_race` read, from its line above. It does not reset the
  count;
- `soft_cap_unread` under 0.1% of `soft_cap_reads`, and the reads' p99 under
  50 ms.

The gate cannot see the overshoot: under `shadow` Python holds every
request. Its admit count is also more than `enforce` will answer, which
passes `key_cap.busy` and `key_cap.untracked` besides.

The setting moves in `rollout.sh`, a Python deploy, and from `off` only once
the edge release that reads the member is pinned on every node: a node on an
earlier release refuses a policy that carries it and passes everything
(`cache.policy`).

The gate was met on 2026-12-28 (design §6), and the setting is `enforce` from
2027-01-06. What each node says after the deploy, when all is well:

| Reason | When |
|---|---|
| `key.key_cap` | goes on for keys that only Python admits (each chat page's key), for strict keys, and for a cap or windows the edge does not read exactly |
| `key_cap.near` | the row of the key with the least room has room for fewer than ten of the request's holds |
| `key_cap.busy` | it has room for ten, but not with what this node counts on the key on top, be it one request: its answers of the last five minutes (up to half a minute more), and the requests it is admitting now |
| `key_cap.untracked` | for five minutes after the node's own process started, whenever the setting moved; later only for a key that finds the node's table of 16,384 keys full |

`edge_would_admit_python_refused` stays silent. Read a few capped keys that
finished a burst too: their usage may stand over the cap (design §4.5). Such a
key's next request is refused with 402 when its estimate fits on none of the
key's rows; with one row it fits on none.

## The way back, fastest first

As §9 and decision 17 give it. Each step leaves the ones after it
untouched, and what the edge admitted ends as before: the cell's auditor
books a marked settle that wins, Python the rest.

1. **One workspace**, seen by a node within 10 s when its reads succeed,
   or by the time the copy it holds is 15 s old (step 1's bound):

   ```bash
   fastpathctl -database $DB decide off WORKSPACE
   ```

   `decide status WORKSPACE` exits 0. This is the first step of any abuse
   pause or key revocation for a workspace that decides (decision 17).

   **Windowed keys only**, every workspace: `fastpath_pilot_key_windows`
   back to `off` in `scripts/deploy/rollout.sh`, a Python deploy; the edge
   passes every windowed key `key.key_window` from its first policy without
   the member, within the policy's 60 s life (§6).
   **Strict keys only**, every workspace: `fastpath_pilot_strict_keys` back
   to `off` in `scripts/deploy/rollout.sh`, a Python deploy; the edge passes
   every strict key `key.budget_strict` within the policy's 60 s life (§7).
   **Capped keys only**, every workspace: `fastpath_pilot_soft_caps` back to
   `off` in `scripts/deploy/rollout.sh`, with the literal that
   `tests/test_edge_policy_publish.py` holds, and a Python deploy; the edge
   passes every capped key `key.key_cap` within the policy's 60 s life, before
   any read (§8). What it already answered ends as before: a marked settle
   that wins is booked by the cell's auditor, a refund or a reap by Python. So
   this alone does not free a node's release or the marks to go back
   ("Stopping, and going back" and "Stopping heartbeat marks, and going back"
   in [`fastpath-deploy.md`](fastpath-deploy.md), which today lets no node go
   back as far as the two releases named next).
   Do this first, and wait out the 60 s, before pinning any node back to a
   release from before #3109 (`ddde9504f`): such a release refuses a policy
   that carries `fastpath_pilot_soft_caps` and passes every request as
   `cache.policy`, every gate off. A release from before #2904
   (`e1ed7b362`) also refuses `fastpath_pilot_strict_keys`, so it needs
   strict keys off as well.
   Under the wildcard, `decide off WORKSPACE` writes an own off row,
   which wins over it; `decide status WORKSPACE` exits 0 with `via` `own`.
   Never `decide delete` an off row to undo a step under an on wildcard:
   it refuses (exit 2), since the workspace would start deciding.
2. **Every workspace the wildcard decides**, within the same bound, its
   own on rows still deciding:

   ```bash
   fastpathctl -database $DB decide wildcard off
   ```

   **Every workspace**, within the same bound:

   ```bash
   fastpathctl -database $DB decide-off-all
   ```

   It prints `at`; `decide-restore -at AT` later turns back on exactly the
   rows it turned off, the wildcard's among them, and no override set
   before it.

   **Async-v1 only**, every workspace: `TR_FASTPATH_EDGE_DECIDE_ASYNC=false`
   in `scripts/deploy/rollout.sh`, a Python deploy. The edge stops deciding
   async-v1 at its first verified policy from a new instance: those
   requests then pass `async.off`, and a deciding workspace's sync
   requests are still answered (`fast-admission-e2-g15-async.md` §6.2
   step 5). Until a node fetches such a policy it keeps deciding async-v1
   on the copy it holds; if every fetch fails, that copy expires at its
   `not_after` (60 s) and the node passes every request, sync and async-v1,
   `cache.policy`, which is not this switch but the broader fallback.
   Slower than the rows, minutes, for a fault that is the async members'
   alone.

3. **The switch**, `fastpathctl -database $DB disable WORKSPACE`
   (`fastpath-turn-off.md`): each node's copy of the switch drops the
   workspace within three seconds (`fastpath/internal/service/switch.go`,
   a copy older than three intervals enables nothing), the decide path
   then passes the workspace's requests `workspace.not_enabled` before any
   admit (the front door's `Off`, `owner.off`, only for a copy that
   changed between the two reads), and the workspace's leases are
   revoked. It is
   the turn-off runbook's lever,
   broader than decide, and leaves the decide rows as they are.
4. **The node attribute**, `fastpath-edge-decide = "false"` in
   `infra/fastpath.tf`, applied, and each node cycled as in step 2 above,
   one at a time, the other serving: minutes to hours, the leases' drain.
   A node not yet cycled keeps `-edge-decide`, and with the rows off it
   answers nothing: a request that reaches the row passes the row's
   reason (step 2: `decide.off`, or `cache.decide` with the copy stale),
   the rest pass earlier. The
   attribute is the way back for the path, not for a workspace.
5. **The route**, `fastpath_edge_route_weight = 0`
   (`infra/fastpath_edge_backend.tf`): a one-line change merged and
   applied (workflow dispatch), which the balancer takes once the url
   map's change has propagated, minutes, not at once; requests in flight
   at the edge finish there. Then the enclave's authorizes go to the
   control plane directly, the edge untouched (`fastpath-deploy.md`,
   "Raising the edge route weight").
