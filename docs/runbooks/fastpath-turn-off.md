# Turning the fast path off for a workspace, and stopping the fleet

The fast path admits only for workspaces its switch enables
(`tr_fastpath_workspace`; `docs/design/fast-admission-production-rollout.md`,
W1). Turning one off ends its leases; only once they have ended may any node
stop (W2). `fastpathctl` does both halves. A workspace whose edge nodes
decide its authorizations (`tr_fastpath_edge_decide`, stage I2) has a step
before the switch: its decide row, first.

## 1. Decide off, then turn the workspace off

First, for a workspace that decides at the edge (`tr_fastpath_edge_decide`,
keyed by workspace, cloud and region; `docs/design/fast-admission-e2-decide.md`
§9, `fastpath-edge-decide.md`):

```bash
fastpathctl -database projects/P/instances/I/databases/D decide off WORKSPACE
```

Without `-region` it writes the workspace's off row in every region the
wildcard may name (us-central1, us-east4, europe-west4 and us-west1,
since 2026-11-15), so the stop is whole; `-region R` writes that region alone.

or, for every row at once, `fastpathctl -database D decide-off-all`. This
is the first step of any abuse pause or key revocation for a workspace that
decides (design decision 17): the edge decides from cached key and
workspace facts, honoured within 15 s, and from a policy whose withdrawn
digest is honoured within 60 s, and it asks the front door, which reads the
switch, only after it has decided; the decide row is the lever it reads
soonest. Each node with `-edge-decide` copies the whole table: a read begins every
5 s and is given 5 s (`fastpath/internal/edge/decide.go`, `DecideEvery`,
`decideCopy.run`), so a row turned off is seen by a node within 10 s of the
commit when its reads succeed. A node whose read fails keeps its last copy,
deciding as that copy said, until the copy is 15 s old (three intervals,
`DecideView.gate`), and then decides nothing (`cache.decide`); so a row
turned off is honoured within 10 s, or by the time the copy a node holds is
15 s old, whichever a node's reads give.
`decide status WORKSPACE` without `-region` reads every one of those
regions: it exits 3 while the workspace decides in any of them, by its own
row or the wildcard row, and 0 while it decides in none, with `via` (`own`,
`wildcard` or `none`) for the first region where it decides, each region's
decision under `regions`, and every row of the workspace's beside. A row of
another cloud stays as it was, so read the rows it prints, or run
`decide-off-all`. A workspace with no row
of its own follows the wildcard row `*` of the cloud and region, and with
none decides nowhere (`docs/design/fast-admission-widening.md` §6). `decide
off` writes the workspace's own off row, which wins over an on wildcard, so
it is the lever under the wildcard too; do not `decide delete` the
workspace's row to turn it off: under an on wildcard deleting an off row is
refused (exit 2), since the workspace would start deciding, and an on row
deleted under it leaves the workspace deciding. To stop every workspace the
wildcard decides, `fastpathctl -database D decide wildcard off`, which
without `-region` turns off the wildcard of every region.
`decide-off-all` turns every row off, the wildcard's too, and prints the
commit timestamp `at` that each row it turned off keeps; `decide-restore -at
AT` with that value turns back on exactly those rows, and no off override
set before the kill (`fastpath-edge-decide.md`, step 1). Nothing of this
touches the switch or the leases.

Then the switch:

```bash
fastpathctl -database projects/P/instances/I/databases/D disable WORKSPACE
```

Run it also for a workspace that `status` already shows off: the enabler lets
a workspace go for its balance or its rank without revoking its leases, which
are then renewed until the streams open under them end, and it writes no
hold.

In one transaction the switch turns off, every open lease of the
workspace is revoked, and the workspace is held, reason `operator`
(`docs/design/fast-admission-widening.md` §5.6), so the enabler never
turns it on again; `fastpathctl enable` removes the hold, and
`fastpathctl release` removes it leaving the workspace off, for the
enabler to manage again (`fastpath-deploy.md`, "Holds"). From then:

- no lease is granted for it;
- each node's copy of the switch drops it within three seconds, since a
  copy older than that enables nothing, and the front door answers `off`,
  the gateway taking today's path;
- an owner finds the workspace off, or its lease revoked, at its next renewal
  round, every five seconds by default and later if a round stalls, and admits
  nothing more under it; whatever the delay, a revoked lease takes no renewal, so
  nothing is admitted under it past its cutoff, the expiry less the skew
  allowance, within the renewal window, 30 seconds, of its last renewal;
- what the leases admitted still settles, is reaped or released.

To turn every workspace off at once, the one switch that empties the
allow-list:

```bash
fastpathctl -database projects/P/instances/I/databases/D disable-all
```

It turns every enabled workspace off and revokes every open lease, also one
of a workspace that was off already, in one
transaction, and in the same one writes the fleet hold `*`, so the enabler
writes nothing while it stands, and a kill row whose time is the `at` it
prints, which every row it turned off keeps as its `changed_at`. The rest
of this procedure then holds for each of them. It is undone by
`fastpathctl release-all`, which removes `*` and every kill row, after
which the enabler turns back on every row the kills stopped that is still
eligible and has no hold of its own; `disable` any that should stay off
first. While the enabler is paused, `release-all` refuses: `enabler
resume` comes first (`fastpath-deploy.md`, "Holds").

### When disable fails

From the release that carries holds, `disable`, `disable-all` and a
`fastpathwatch` trip write the hold tables in the switch's transaction,
so on a database the migration has not given `tr_fastpath_workspace_hold`
and `tr_fastpath_kill` they fail outright and turn nothing off (exit 1;
a watch prints `turn_off_failed` and `fallback`). `fastpath-deploy.md`,
"Taking a pinned release", says how to check the tables exist. What still
works:

- **The `fastpathctl` of the release before holds.** Its `disable` and
  `disable-all` write the switch and the revocations alone. Copy it from
  the release bucket by that release's commit (the `fastpath_release`
  pinned in `infra/fastpath.tf` before the one that brought holds):

  ```bash
  gcloud storage cp gs://tr-fastpath-releases-quill-cloud-proxy/fastpath/COMMIT/fastpathctl /var/tmp/fastpathctl-before-holds
  chmod +x /var/tmp/fastpathctl-before-holds
  /var/tmp/fastpathctl-before-holds -database $DB disable WORKSPACE
  ```

  Its stops hold nothing: once the tables exist, `fastpathctl
  hold-backfill` holds them, before the enabler is armed.
- **`TR_FASTPATH_PILOT_ENABLED=false`**, a control-plane deploy: every new
  authorize of every workspace takes today's path. It revokes no lease;
  the switch is still what ends them.
- **`fastpathctl decide off WORKSPACE`** works on any database, but stops
  only the edge deciding for the workspace (step 1): Python's front door
  call still leases it.

The decide rows are read by `fastpathctl` and by every node whose unit
carries `-edge-decide` (the copy above; a node without the flag reads
them for its shadow's counts alone and answers nothing). `disable` and
`disable-all` leave the decide rows as they are, so a workspace turned back
on decides wherever its rows still say on: turn decide off as well if it
should not.

## 2. Wait for its leases to end

A revoked lease expires within the renewal window, 30 seconds, of its last
renewal. Past its expiry and the skew allowance the auditor marks it
draining and stores its boundary after the fence. It closes the lease once
its holds have ended: the first tick that finds no hold open notes when,
and a tick at least the skew allowance, 2 seconds, after that closes it.
Holds its owner listed end as they settle or are reaped; holds no list
named are taken to have ended only from the expiry plus a hold's longest
life, 2 hours 20 minutes, plus the grace, a minute. Closing returns what its
donors held. Then the pending worker does each pack's work and drops its
winners' staged records, and once the lease has retired, closed with its
work done, it drops the rest of the lease's staged records, about a
minute later.

These are the earliest times, not limits. The auditor ticks every second
and the pending worker sweeps every five seconds by default, dropping
retired leases' staged records at its first sweep and then at most once a
minute, and a step that fails waits for the next. Only the check below
says when the workspace is done.

Every node keeps running meanwhile: the auditor, the ticker, the stager and
the pending worker are what end the leases. A fleet stopped with a lease
open leaves its reservation held.

A revoked lease drains only as fast as the auditor acknowledges its
records. If **TR Fast path: auditor lag** or **TR Fast path: auditor
acknowledges nothing** is open while you wait, the drain is stuck behind
an auditor member, not slow (`fastpath-alerts.md`, "Auditor lag"). A
member with a Spanner call stuck for a minute stops itself and is
started again by systemd, its leases going to the other members; that
restart is the watchdog's, and the drain resumes once the alert closes.
If it does not close, take a goroutine dump of the stuck node before
anything else (`fastpath-alerts.md`, "A goroutine dump of a hung node"):
a restart erases what the hang waits on. Restarting its unit
(`sudo systemctl restart fastpath`) then hands its leases to the others as
the watchdog would; stopping nodes for good does not end their leases.

## 3. Check

```bash
fastpathctl -database projects/P/instances/I/databases/D status WORKSPACE
```

It reads the workspace's switch, leases, donors, credit rows, pending packs
and staged records, by the workspace's keys and read only, and prints them.
It exits 0 once the workspace is off, no lease of it is open or draining, no
closed lease is not yet retired, its leases' donors hold nothing, no pack's
work is pending and no staged record is left; it exits 3, and says why,
until then. When closed leases are not yet retired, it also prints
`kept_leases` and adds a `why_not` line naming each lease kept by an open
authorization row (`closed lease LEASE is kept by open row AUTH`). It checks
for open rows only among the first 100 closed leases not yet retired, in
lease id order, so a kept lease past those 100 is not named until earlier
ones retire. Run it until it exits 0. Done stays done: no lease is granted for
a workspace off, and nothing is staged for a lease once it has retired. Any
other exit means the check did not finish, and says why.

## 4. Only then stop nodes

Once every enabled workspace has been turned off, and every workspace that has
a row in `tr_fastpath_workspace` has been checked done, also one that was off
already, the nodes may stop: one that the enabler let go for its balance or
its rank can still have a lease, and with it a reservation, that only running
nodes end. If `status` of such a one counts an open lease, `disable` it too,
though its switch is off.
They may stop only after the enclave's authorize route no longer sends
through them. A workspace's switch does not move that route: at
`fastpath_edge_route_weight` 100 (`infra/fastpath_edge_backend.tf`) every
authorize, the pilot's and everyone else's, reaches the control plane
through the nodes' edge, so stopping them all stops authorize. First apply
the weight 0, the way back that comment names (a one-line change whose plan
changes the url map only), and wait until the edge's request count
(`loadbalancing.googleapis.com/https/backend_request_count` for
`tr-fastpath-edge-backend`) has fallen to none for a few minutes, plus the
route's 24 s timeout; then stop the nodes. Stopping one node at a time, the
other serving, as `fastpath-deploy.md` does for a release, needs no change
to the route.

## A lease that does not end

A lease stopped at a gap does not close by itself. The alerts name it. A person
refills it from the settle log's archive (`fastpath-alerts.md`, "Refilling a
lease that stopped at a gap"). Until then it stays reserved, and the nodes keep
running. An `unreadable_record` alert is another matter: its lease can close
without that record, and `fastpath-alerts.md`, "The kinds", says what to do.
