# P1, synthetic load on one internal workspace

Stage P1 of `docs/design/fast-admission-production-rollout.md`: load inside
production's network, from a fast path node against the nodes' front doors,
on one workspace of our own that no request of a customer's touches, under
W3's watch, with the load's own audit after each run. It enters on the
counter reconciler counting leases (`storage_gcp_counter_reconcile.py`),
`fastpathctl`'s audit, and the generator's `-workspace` and `-database`, all
on `main`.

## What is done by hand, once

1. **The workspace, its funding and its tier**, in one step the operator
   runs on a machine signed in to GCP as themselves
   (`gcloud auth application-default login` once): a workspace of their
   own named `fastpath-synthetic` with no API key, so nothing but leases
   can spend from it; funded by an admin grant through the typed ledger
   with an event ID that makes a retry idempotent; and put at trust tier 1
   by the override the internal admin route sets, since a grant is not a
   payment and the rows would stay at tier 0, which the fleet refuses. Dry
   run first, then `--apply`; the console has no way to create a
   workspace, and the script is idempotent:

   ```bash
   uv run python scripts/provision_fastpath_p1_workspace.py --email operator@example.com --apply
   ```

   Tier 1 was P1's; the widening's WS0 reruns it with `--tier 3
   --identity-bypass` ("The money settings" in `fastpath-deploy.md`).
   It prints the workspace's ID and `credits_total_microdollars`, what
   the credit rows hold once the grant is in (`100` USD is `100000000`
   micro-credits, plus whatever an owned workspace of the name already
   held): that total is the `FUNDED` of every audit below. Nothing of the
   fast path moves `total_credits`.
2. **The nodes' monitoring read**, for a watch run on a node beside the
   writer roles P0 gave the nodes' account:

   ```bash
   gcloud projects add-iam-policy-binding quill-cloud-proxy --member=serviceAccount:tr-fastpath-node@quill-cloud-proxy.iam.gserviceaccount.com --role=roles/monitoring.viewer --condition=None --quiet
   ```

3. **A release from P1 on** pinned in `infra/fastpath.tf`
   (`fastpath_release`), so the nodes carry `loadgen`, `fastpathwatch` and
   `load-mix.json` in `/opt/fastpath`; then each node takes it
   ("Taking a pinned release", `fastpath-deploy.md`).
   Done 2026-10-13 02:10Z with bfa94e22e.

## Before a run

The load generator's machine is stopped between runs, and its account
(`tr-fastpath-loadgen`) reads the release bucket and nothing else
(`infra/fastpath.tf`). `fastpathctl` is not installed on it: every
`fastpathctl` command of this page is run on a serving node. A run of at most
128 a second can go from a serving node ("Each run"), and then nothing of
this section is done. For a run from the machine the operator does this, and
goes on only when a step has done what it says. If one has not, remove
whichever of step 3's bindings was made and stop the machine, as at the end of
this section. A run that is called off once its load has started ends in this
order, since the watch turns the workspace off with those bindings: stop the
watch, see that `pgrep -a 'loadgen|fastpathwatch'` on the machine prints
nothing, turn the workspace off from a serving node with `disable $WS`, and only
then remove the bindings and stop the machine.

1. **Start the machine**: a reviewed change that sets
   `local.fastpath_loadgen_running` to `true` in `infra/fastpath.tf`.
   Started by hand instead, the next apply of `infra/` stops it, in the
   middle of a run if one is on.
2. **Check its release, once its start script has ended.** The script
   installs the pinned release at every start, after the machine shows as
   running, and one that could not leaves the files that the machine had. On
   the machine, this returns when the start is over, and must print
   `inactive`:

   ```bash
   systemctl is-system-running --wait; systemctl show google-startup-scripts -p ActiveState --value
   ```

   Then run the check of `/opt/fastpath/release` and the three installed
   files that `fastpath-deploy.md` gives for the load generator ("Marking
   heartbeats", step 1).
3. **Grant what the run needs, with an end.** `END` is a UTC time written
   out, such as `2027-01-05T18:00:00Z`, at least an hour past the end of the
   run and of its outstanding work: the watch turns the workspace off with
   these rights, so if they end first it stops the generator and leaves the
   workspace on. Keep a session open on a serving node all the while, ready
   to run `/opt/fastpath/fastpathctl -database $DB disable $WS`.

   ```bash
   gcloud spanner databases add-iam-policy-binding trusted-router --instance=trusted-router-nam6 --project=quill-cloud-proxy --member=serviceAccount:tr-fastpath-loadgen@quill-cloud-proxy.iam.gserviceaccount.com --role=projects/quill-cloud-proxy/roles/trustedRouterFastpathData --condition="expression=request.time < timestamp('$END'),title=fastpath-load-run"
   gcloud projects add-iam-policy-binding quill-cloud-proxy --member=serviceAccount:tr-fastpath-loadgen@quill-cloud-proxy.iam.gserviceaccount.com --role=roles/monitoring.viewer --condition="expression=request.time < timestamp('$END'),title=fastpath-load-run" --quiet
   ```

   The database role lets its holder write any table until `END`.
4. **See that they work**, before the workspace is turned on: a grant can take
   minutes to reach the machine. There, both must answer, the first with
   `1`, the second with `200`:

   ```bash
   gcloud spanner databases execute-sql trusted-router --instance=trusted-router-nam6 --project=quill-cloud-proxy --sql="SELECT 1"
   curl -sS -o /dev/null -w '%{http_code}\n' -H "Authorization: Bearer $(gcloud auth print-access-token)" 'https://monitoring.googleapis.com/v3/projects/quill-cloud-proxy/metricDescriptors?pageSize=1'
   ```

After the run, remove its two bindings: the same commands with
`remove-iam-policy-binding` in place of `add-iam-policy-binding` and the same
`END`, since only the exact condition matches. A run with another `END` has
two of its own. After the last run, copy the logs off, since `/tmp` is
emptied when the machine next starts, and set
`local.fastpath_loadgen_running` back to `false`: the apply stops it.

## Each run

From the load generator's machine (`tr-fastpath-loadgen`, which carries the
pinned release's `loadgen`, `fastpathwatch` and `load-mix.json` and runs no
node), over IAP; up to 128 a second a node does as well, since past that
rate a generator beside its front door and owner measures itself too:

```bash
gcloud compute ssh tr-fastpath-loadgen --zone=us-central1-c --project=quill-cloud-proxy --tunnel-through-iap
```

Past 128 a second, use `fastpath/testdata/load-mix-small.json` (copied to the
machine) so a run's spend stays small, and raise `-max-undelivered` with the
rate: the auditor acknowledges only after each one-second commit, so its
count runs at about a second of records by construction, and 1,000 stops a
run at 1,000 a second that is not behind (`fast-admission-p1-results.md`,
run 15). `-max-oldest` stays the backlog's guard. The pilot's watches read
the same subscriptions with a ceiling of 1,000: stop them (SIGTERM, which
leaves their workspaces as they are) before a run that will pass it, and
start them again once their 25-minute window has passed its peak.

with `DB=projects/quill-cloud-proxy/instances/trusted-router-nam6/databases/trusted-router`,
`WS` the workspace's ID, `FUNDED` the `credits_total_microdollars` the
provisioner printed, and `FRONT`
the serving front doors, read from the fleet's members (a node keeps its
IP only until it is replaced, as the apply of 2026-10-13 01:38Z replaced
both; the node's own identity reads Spanner and cannot list instances).
They are us-central1's alone, whose addresses begin with `10.128.`: the watch below
reads that region's subscriptions, and would not see what a node of us-east4 does.
Stop if `echo "$FRONT"` shows nothing: the read failed:

```bash
FRONT=$(gcloud spanner databases execute-sql trusted-router --instance=trusted-router-nam6 --project=quill-cloud-proxy --sql="SELECT address FROM tr_fastpath_member WHERE state = 'serving' AND 'frontdoor' IN UNNEST(roles) AND STARTS_WITH(address, '10.128.') ORDER BY address" | tail -n +2 | sed 's#^#http://#' | paste -sd, -)
```

0. **The floor.** The generator's latencies include the hop from this
   node to each front door, a zone away for one of them, so read the
   floor first and keep it with the run's numbers: an empty
   `/owner/ping` from here, thirty samples per front door on one
   connection, the median and the slowest; the first command is this
   node's front door, the second the other's (`FRONT` lists two).

   ```bash
   curl -sS -o /dev/null -w '%{time_total}\n' $(for i in $(seq 1 30); do printf '%s/owner/ping ' "${FRONT%%,*}"; done) | sort -n | awk '{a[NR]=$1} END {printf "p50 %.2f ms max %.2f ms\n", a[int(NR/2)]*1000, a[NR]*1000}'
   curl -sS -o /dev/null -w '%{time_total}\n' $(for i in $(seq 1 30); do printf '%s/owner/ping ' "${FRONT##*,}"; done) | sort -n | awk '{a[NR]=$1} END {printf "p50 %.2f ms max %.2f ms\n", a[int(NR/2)]*1000, a[NR]*1000}'
   ```

   On 2026-10-14 after run 5: 0.41 ms to this node's front door, 2.54 ms
   to the other's (`fast-admission-p1-results.md`).
1. **On**, once the floor has been read from every front door.
   `/opt/fastpath/fastpathctl -database $DB enable $WS`. A watch that ends
   with exit 1 may have left the workspace on: turn it off with `disable $WS`
   in the same way, and read what it printed. If it had started the
   generator, the run is audited like any other.
2. **The load, under the watch.** One command: the watch opens its reads
   and takes its first look, and only then starts the generator it is
   given after `-run`, so no load runs unwatched and `-max-spend` counts
   the whole run. The generator asks the store, as a grant would, whether
   the workspace is enabled, funded and at the tier, and refuses to start
   otherwise. It is given the nodes' own money settings for that ("The money
   settings" in `fastpath-deploy.md`), or it would read a lower-tier
   workspace as refused: `TIER`, `FLOOR`, `ALLOWANCE2` and `ALLOWANCE1` are
   `fastpath_required_tier`, `fastpath_floor`, `fastpath_allowance_tier2` and
   `fastpath_allowance_tier1` in `infra/fastpath.tf`. Past any of W3's ceilings for P1, or
   once the watch cannot see, it stops the generator and turns the
   workspace off, exiting 3 and printing why
   (`docs/runbooks/fastpath-watch.md`); when the generator ends on its
   own, the watch ends with it, exiting 0 with the workspace left on:

   ```bash
   /opt/fastpath/fastpathwatch -database $DB -project quill-cloud-proxy -instance trusted-router-nam6 -subscriptions auditor,stager -workspace $WS -max-cpu 0.35 -max-undelivered 1000 -max-oldest 2m -overdue 5m -max-overdue 0 -max-spend $((FUNDED / 10)) -run /opt/fastpath/loadgen -front $FRONT -mix /opt/fastpath/load-mix.json -workspace $WS -database $DB -required-tier $TIER -floor $FLOOR -allowance-tier2 $ALLOWANCE2 -allowance-tier1 $ALLOWANCE1 -rate 1 -duration 10m -log /tmp/p1-$(date -u +%Y%m%dT%H%M)Z.jsonl
   ```

   The generator's report is its standard output, the watch's answer the
   command's last line. The watch names the stage's own subscriptions,
   `auditor` and `stager`, whose backlog age is the stage's. The two
   archive subscriptions are left out: Pub/Sub's own writer, not the
   stage, writes them to Cloud Storage in batches of up to 60 seconds
   (`max_duration` in `infra/fastpath.tf`), so a message waits that long
   by design and can wait longer while the writer catches up after a
   burst. At run 1 the window was 300 seconds, and the age ceiling of 2
   minutes, below it, stopped the run
   (`docs/design/fast-admission-p1-results.md`). Their backlog is W7's
   alerting's to watch. A stop is a finding: the run's note says which
   ceiling and why before the next run.
3. **The audit, after every run:**

   ```bash
   /opt/fastpath/fastpathctl -database $DB -funded $FUNDED audit $WS
   ```

   exits 0 with `"problems": []`, or 3 naming each way the rows break the
   identity (§4.7), book usage below what the retained leases booked, or
   decide an authorization twice. A problem stops the runs until it is
   explained.
4. **The numbers**, into `docs/design/fast-admission-p1-results.md`: from
   the report, `latencies["authorize admitted"]` against the 10 ms budget,
   the outcomes, and `not_started`; from Cloud Monitoring, Spanner commits
   and CPU over the run; from the nodes' logs, renewals, auditor commits,
   Pub/Sub latency and redeliveries.

The first run is one generation a second. Before the rate is raised past
it, the stops P1 can produce are exercised once at that rate. A stop
worth the name ends a running load: a ceiling the stage is already past
at the watch's first look stops it before any load (exit 3, the workspace
off, no generation sent), which proves nothing about a running one.

- Spend: `-max-spend 1`. The first settle breaches it with the load
  running. Evidence: the generation log named by `-log` has a line before
  the stop, and the watch's answer names the ceiling and the load
  (`"load": "exited"`); then
  `/opt/fastpath/fastpathctl -database $DB status $WS` at exit 0, and the
  workspace enabled again.
- A lost view: the one `-run` gives, at the start: the command with
  `-subscriptions` naming one that does not exist exits 1 before any
  generation is sent, the report empty and the workspace left as it was.

The other stops are held by the watch's tests (`fastpath/internal/watch`,
`fastpath/cmd/fastpathwatch`) and not exercised live, a stated deviation
from W3's "each stop exercised", recorded in the P1 results document:

- The CPU ceiling: production's CPU cannot be raised to order, and a
  ceiling under the idle reading stops the stage before any load.
- The backlog and pending-work ceilings: both nodes run every role, so
  stopping one node's `fastpath` unit leaves the other consuming the
  stager's subscription and sweeping the pending packs, and the backlog
  never forms; the nodes have no way to suspend those workers alone.
- A view lost once the load runs, which stops the stage after `-misses`
  looks.

Each later run raises `-rate` by a step toward the design's benchmark rate
(§6), within the same ceilings.

## The mix

`fastpath/testdata/load-mix.json` holds the hold estimates and the bill as
a share of the hold from two hours of production's settled reservations
(2026-10-12), read through `tr_reservation_by_terminal` as the rollup
reads them, and the refund share. The stream share and the heartbeats per
stream are assumptions, stated here, until a run measures them from
ClickHouse's `activity_generations` on a node; a change to the mix is a
change to the fixture, reviewed.

## Way back

`/opt/fastpath/fastpathctl -database $DB disable $WS` revokes the
workspace's open leases with the switch, and
`/opt/fastpath/fastpathctl -database $DB status $WS` exits 0 once nothing
of the fast path is left of it (W2). The workspace's credit stays its own.

**While us-east4 has a node, its check uses this workspace each minute** ("The second
region's check" in `fastpath-deploy.md`). A `disable`, and a trip of the watch, leave a
hold that the enabler keeps, so the check fails from then on, and its silence pages.
Before a run, snooze `TR Fast path: second region cell check silent`. After it,
`enable $WS` again, read a passing line of the check on each node there, and end the
snooze. If the workspace was off, the week that the region is on trial begins again.
