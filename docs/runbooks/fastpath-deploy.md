# Deploying the fast path's nodes without losing leases

A node's owner holds leases, and the holds under them belong to requests in
flight. A deploy that stopped a node holding them would leave their holds
to expire and be reaped by the auditor, up to a hold's life and the grace
later, rather than settle (`docs/design/fast-admission-production-rollout.md`,
W8). So a node is replaced, never restarted in place: the new one starts
beside the old, the old is marked leaving, and it stops only once its
leases have ended.

Only a commit whose CI passed is deployed: the node built from a commit on
main whose checks all passed.

## For each node replaced

A node replaced under its own name leaves its edge instance group
(`infra/fastpath_edge_backend.tf`) empty until the next apply adds it back:
the apply that replaces the node compares membership by the node's self
link, which the replacement keeps. Once the new node serves, run the
infrastructure apply again (workflow dispatch) and check the backend's
health reports it; until then the balancer sends the enclave's calls to
the other node only.

While the new node and the old ones serve together, the hourly gates of a route
weight, the settles' and the heartbeats', are given all of them, in `NODES`, their
names with a comma between. The hour in which the new node starts cannot be
read, with it or without it, nor can a pool that has that hour in it. So the new node's start is a prescribed restart, and
both reads begin afresh at the first hour boundary at least five minutes after its
systemd start line: the pool with `--start` at that hour, the first hourly read
too without `--previous-end`, and both with the `--restart-journal` that has that
line ("Raising the settle route weight", `comparison`). The passes counted before
are lost, so make the node when a weight has all of its own, before the next. What
that section says of a node that is removed holds later, when an old one goes.

1. Start the new node, at an address of its own, and check that the fleet
   can use it:

   ```bash
   fastpathctl -database projects/P/instances/I/databases/D node NEW_ADDRESS
   ```

   says `"State": "serving"`, `"Live": true` and the roles the old node has
   in `"Roles"` (and exits 3, since it is not leaving). Its row says only
   that it reaches Spanner: from another node of the fleet, the probe the
   front doors make of an owner,

   ```bash
   curl -sS -o /dev/null -w '%{http_code}\n' http://NEW_ADDRESS/owner/ping
   ```

   must answer `204`. A node its peers cannot reach, or started without the
   owner role, is found here, before the old one is marked leaving. A node
   that runs an auditor member too says so in `"Roles"`; a new node without
   it does not replace one with it.
2. Mark the old node leaving, with SIGUSR1 to its process; where it runs as
   a systemd unit named `fastpath`:

   ```bash
   sudo systemctl kill -s USR1 fastpath
   ```

   Its owner retires: it asks for no lease, admits nothing more and closes
   its leases to admission, while it serves their holds; its row says
   leaving, and the front doors give it no new request, its heartbeats and
   terminals still reaching it. The balancer stops sending to the node once
   USR1 marks it leaving: its edge's `/internal/gateway/edge/health` answers 503.
3. Wait until it owns no open lease:

   ```bash
   fastpathctl -database projects/P/instances/I/databases/D node OLD_ADDRESS
   ```

   exits 0 once the node is leaving and owns no open lease: each lease's
   holds have ended and its final checkpoint has marked it draining, for
   the auditor to close. It exits 3, saying why, until then. A grant is
   taken only for a member serving, read in the grant's transaction, so a
   grant the owner asked for before it was marked leaving is either counted
   here or refused; none lands after.

   How long: a stream's hold ends at its terminal, or once its last
   heartbeat's deadline and the grace, a minute, have passed, when its
   owner reaps it. A hold whose terminal never comes, a request that does
   not stream and whose settle was lost, has no heartbeat to reap it by,
   and keeps its lease open for its whole life, 2 hours 20 minutes. Once a
   hold's life and the grace have passed since the owner retired, it
   renews its leases no more: each expires within the window, 30 seconds,
   and the auditor drains and closes it, reaping holds no terminal reached.
   So the wait is minutes as a rule, and at most about 2 hours 22 minutes
   and the auditor's next sweeps. A node still not done after that owns a
   lease the auditor cannot close: see below.
4. Stop it, with SIGTERM; as a systemd unit:

   ```bash
   sudo systemctl stop fastpath
   ```

   Owning no open lease, it has nothing to hand off.

## For each auditor member replaced

The auditor role ends leases (`fastpath-turn-off.md`), so one always runs:
auditor members are replaced one at a time, and the new one is seen to run
before the old one stops.

1. Start the new member, at an address of its own (`-address`, which names
   its row), and check it is a member:

   ```bash
   fastpathctl -database projects/P/instances/I/databases/D node NEW_ADDRESS
   ```

   says `"Roles": ["auditor"]` (every role, for a node that runs the
   admission roles too), `"State": "serving"` and `"Live": true`. Its row
   says it reaches Spanner and heartbeats; the subscriptions are shared, so
   its own consumption cannot be told from the old member's while both run.
2. Stop the old member, with SIGTERM, if it runs the auditor role alone:
   an auditor member keeps no state of its own, so one stopped loses
   nothing, and the new one takes the subscriptions' messages from there.
   A node that runs the admission roles too holds leases: it is replaced
   as a node is, above, SIGUSR1 and `node` exiting 0 before SIGTERM, since
   SIGTERM alone hands its holds off.
3. Watch the auditor subscription's oldest unacknowledged message, what
   `fastpathwatch` reads of it (`fastpath-watch.md`) and W7's alert on it,
   for ten minutes: it stays under a minute while the new member consumes.
   Climbing, the new member does not: start the old one again, which takes
   the backlog up, and look at the new one's logs.

## A forced exit

When a node must stop before its leases end, SIGTERM it without waiting.
It marks itself leaving, and its owner hands its leases off within
`-hand-off`: their open holds are listed for the auditor, which then knows
them without their heartbeats and ends them, by a terminal or a reap. A
lease not handed off in time, or a node killed outright, is a crashed
owner's: its lease expires within the renewal window, 30 seconds, and the
auditor drains and closes it, reaping holds no terminal reached once their
life and the grace have passed. A stream cut off is charged its last
snapshot rather than its settle.

That recovery is the auditor's, and it has a limit: it does not close a lease
stopped at a gap in its settle log, which is a record that the auditor never
received (`fastpath-turn-off.md`). The lease stays, its holds held against the
workspace's allowance, until a person refills it from the log's archive
(`fastpath-alerts.md`, "Refilling a lease that stopped at a gap"). So after a
forced exit, once the process is gone, fence its row and check that its leases
do close:

```bash
fastpathctl -database projects/P/instances/I/databases/D leave OLD_ADDRESS
fastpathctl -database projects/P/instances/I/databases/D closed OLD_ADDRESS
```

A node killed before it was marked leaving stays `serving` on its row,
and a grant it asked for could still land after a check: `leave` marks the
row leaving at whatever epoch, so a grant either landed before it, and is
counted, or is refused after it. `closed` refuses a row not leaving. It
exits 0 once the node owns no lease open or draining, whatever else its
row says. Until then it exits 3 and lists each lease left, its workspace,
ID and state, and `"Gap": true` for one stopped at a gap. `node` is not this check: a draining lease stopped at
a gap is not open, so `node` says done while the lease is held. One left
past the bound above is a page to a person: it is refilled if `"Gap"` is true,
and otherwise the auditor's alerts say why it waits.

## A record field the auditors must read first

A new field on a settle-log record is refused by an auditor from before
it, which passes over the record with an alert. The owner's next record
that it can read shows the gap, and the lease stops there: a settle
acknowledged past it has its charge lost. With no such record the lease
can close without the one refused. So a new field takes two releases, and
no flag. The first has every auditor read the field and the owner state
nothing new; it is deployed as any release is, beside auditors from before
it. The second has the owner state the field. It is pinned only once every member runs the first or a
later one: check the release each node runs, as "Taking a pinned release"
below does, before the pin, and if a node runs an earlier release, bring
it to the first before the second is pinned anywhere. Nodes replaced by one apply, or one at a time,
then never mix an owner that states the field with an auditor that does
not read it. The first such field was the hold's boot binding on its
first heartbeat record: one release read it and stated none, and the one
after it states it. The second is a stream's reap deadline
(`record.Snapshot.ReapDeadline`, docs/design/fast-admission-streams.md
section 4.6 item 4): the release that reads it leaves the owner's
`RecordReapFloor` off, and the one after it, pinned as above, turns it on
in the service's defaults. Until then each owner still waits for the floor
before it reaps a stream's hold itself; only an auditor that drains a lease
reaps at the heartbeat's deadline plus the grace.
The third is a stream's ceiling (`record.Record.Ceiling`, written `ceil`,
docs/design/fast-admission-streams.md section 12.4): the release that reads
it (PR 2, #2355) leaves the owner's `RecordCeiling` off, and its auditors keep the
ceiling in `tr_lease_hold.ceiling`, so `scripts/deploy/migrate_fastpath.sh`
gives the table that column before any auditor or owner of that release
is deployed. Before pinning that release, find `tr_lease_hold.ceiling:
added` or `tr_lease_hold.ceiling: already present` in the migration step
of a successful control-plane deploy at or after its merge: an auditor of
that release on a database without the column stops committing and
reaping until the column is there. The release after it (PR 3), pinned as
above, turns `RecordCeiling` on in the service's defaults: a stream
admitted with a ceiling then has its heartbeats run past its hold to the
ceiling, and its heartbeat, hand-off and reap records carry `ceil`. No
gateway sends a ceiling while PR 4's setting `fastpath_stream_ceiling`
(`TR_FASTPATH_STREAM_CEILING` in `rollout.sh`, turned on by #2417) is off,
and while it is off that release writes the same records as the one before it. PR 4's release
also reads the edge policy's `fastpath_stream_ceiling` member, which a node
from before refuses with the whole policy: the setting moves only once that
release runs on every node (`fastpath-streams.md`, "The ceiling beside the
hold"). Once a record may carry `ceil`, no auditor goes below PR 2's
release until every such record is applied (each lease's commit version is
past it, or the lease is closed), and while a hold may have a ceiling an
owner below PR 3's cuts its stream at the hold, refused rather than
overcharged (docs/design/fast-admission-streams.md section 12.4,
"Rollback").
The fourth is a heartbeat's token counts and endpoint
(`record.Snapshot.Counts` and `Endpoint`), which a reap answers with
beside its charge. The release that reads them (#3566) leaves two of the
service's defaults off, and the one after it, pinned as above, turns both
on: the owner's `RecordFullHeartbeat`, which keeps them in its heartbeat, hand-off
and reap records, and the front door's `AnswerReapSnapshot`, which gives a
reap's answers `SnapshotSeq` (0 for a hold no heartbeat reached) and, for a
heartbeat that had counts, `Snapshot`. No column is added: an auditor keeps
them in `tr_lease_hold.snapshot_usage`, behind two bytes that mark the new form.
Pin either release on the serving nodes, one at a time, and then on
the load generator. Before the first, audit each workspace with a lease
with that release's own `fastpathctl`, since the one a node has installed
does not look at the holds. On a node, with the release's commit and the
`sha256sums` of its entry ("Pinning a release"):

```bash
(
set -euo pipefail
DB=projects/quill-cloud-proxy/instances/trusted-router-nam6/databases/trusted-router
AUDIT="$(mktemp -d)"
cd "$AUDIT"
gcloud storage cp gs://tr-fastpath-releases-quill-cloud-proxy/fastpath/COMMIT/SHA256SUMS .
gcloud storage cp gs://tr-fastpath-releases-quill-cloud-proxy/fastpath/COMMIT/fastpathctl .
echo "SHA256SUMS_DIGEST  SHA256SUMS" | sha256sum -c -
sha256sum --ignore-missing -c SHA256SUMS
chmod +x fastpathctl
./fastpathctl -database "$DB" audit WORKSPACE
)
```

A digest that differs ends it before the audit, with exit 1. Pin only once
every workspace's audit exits 0 (3 is a problem it lists). An auditor of
that release refuses a commit that writes a hold whose snapshot is not
whole, and never reaps a hold that has none and that no hand-off listed, so
its lease cannot close.

Once the second has run on any node, no node goes below the first: an
auditor from before it cannot read the records and passes over them with an
alert, so their lease stops at the gap or closes without them, and it reads
the column's new form as the old, so that a reap's record loses the counts
and the endpoint. Turning the two defaults off
again is safe only while the router does not send the fields. Once it does,
an owner with them off drops the counts, and a stream admitted then can be
reaped without them; and step 4's last router release, whose reaper
records what the answers say, takes one without `SnapshotSeq` as a hold
not yet decided. So roll back in the order of "Later step 4 rollback
sequence" (below), the senders before these two, and going forward again
repeats its wait for older streams from the new start.

The holds' tables are the same kind of gate, for the stops rather than
the auditors: a release carrying holds is pinned, and its `fastpathctl`
and `fastpathwatch` used, only once `tr_fastpath_workspace_hold` and
`tr_fastpath_kill` are found created or already present in a successful
control-plane deploy's migration step ("Taking a pinned release").

A field on a front door's or an owner's request (`EchoGranted`, or `Counts`
and `Endpoint`, on a heartbeat) is refused by a node from before it, which
decodes strictly. It is sent only when set, so nothing changes until a
gateway sets it: owners take it before front doors, and the control plane
sets it only once every owner and front door runs a release that takes it
(check as "Taking a pinned release" below does). `Counts` and `Endpoint`
wait longer: the first release of the fourth case above takes them, and its
owners drop them. The control plane sets `TR_FASTPATH_HEARTBEAT_FIELDS` only
once every node runs the second, with both defaults on, and the control
plane's own readers of the answers serve everywhere. It is on (#3592). Before
any node goes back to the release before the second, revert #3592, which sets
it to false in `scripts/deploy/rollout.sh` and in the test that pins that line,
and wait for that deploy in every region. Turning it on again starts step 4's
census over ("Running the lease census" below).

The winning full record's SHA-256 (`Digest`, 32 bytes in standard padded base64,
omitted when absent) on `OwnerTerminalAnswer`, `TerminalAnswer` and
`DispositionAnswer` (docs/design/fast-admission-terminals.md section 4.2 and
section 8 step 6) is switched by the front door's `AnswerDigest`, on in
`service.Defaults()` from the release after #3661's. It is allowed only on
answers stating a winner with a full record (`won` with `settle` or `reap`, or
`settled` with outcome `settled` or `reaped_snapshot`), and an answer without
it stays valid. While
`AnswerDigest` is off, `Handler` clears `Digest` on `POST /owner/terminal` (and
whenever its `FrontDoor` is nil), `RelayTerminal` clears it on
`POST /peer/terminal`, and `FrontDoor` leaves it out of `/v1/settle`,
`/v1/refund` and `/v1/disposition`, so no wire answer carries one. (One answer
of this release differs with every switch off: a settle or refund that goes to
the drain log, for an authorization that already has a row there, its own or
another terminal's, is answered with the written disposition when that is
final and can be read, where it was answered `recorded` before.)
Because every reader decodes strictly and refuses an unknown field, pin the
reader release on every front door and owner node and the load generator, and
deploy the control plane's reader in every region, before turning `AnswerDigest`
on. The settle drain is a reader with a deploy of its own, after the regions':
check that the `trusted-router-settle-drain` service's serving revision in
`us-central1` runs the reader too and the one before it has drained away, or
its leased retries fail and are parked. No
schema or settle-log record change is required; rolling back clears
`AnswerDigest` on every node before any reader, the settle drain among them,
rolls back.

A settle's origin and its full record's publish interval (from when the front
door began publishing to when Pub/Sub acknowledged it;
`docs/design/fast-admission-terminals.md` section 4.3 and section 8 step 6) are
switched by two booleans, both on in `service.Defaults()` from the release
after #3661's:

- `frontdoor.Config.SendOrigin` sends `Origin`, `PublishBegan` and
  `PublishAcked` (omitted when empty or zero) on `OwnerTerminal` across
  `Owners.Terminal` and `Peers.Terminal` (in `terminalAt` and `RelayTerminal`).
  While it is off, a front door sends none of the three to an owner or a peer
  (including when relaying or routing to an in-process owner); receiving them on
  `POST /owner/terminal`, `POST /peer/terminal` or `Local.Terminal` needs no
  switch.
- `owner.Config.RecordOrigin` writes `origin`, `began` and `acked` (omitted when
  empty or zero) on a settle record in the settle log, for both direct settles
  and adopted drain-log rows. While it is off, every settle-log record keeps its
  prior bytes.

The control plane has a switch of its own, `TR_FASTPATH_FULL_RECORD`. With it
on, both the routers of every region and the settle drain
(`trusted-router-settle-drain`, which copies the setting when it is deployed)
state an `Origin` on each settle they send (but for one whose full record is
over 2 MiB, or could not be made, which goes in the short form with none), and a
front door of the release before answers 400.

Two paths carry them without a switch: the record-topic message carries the
`origin` attribute (`settlelog.OriginAttr`) whenever `SettleOf.Origin` is set,
which an older stager ignores; and `store.Append` writes `origin`,
`publish_began` and `publish_acked` to `tr_lease_drain` directly because those
columns (and `tr_lease_staged.origins`) already exist before this release runs.
Because owners, peers and auditors decode strictly and refuse unknown fields,
run this release on every node (front door, owner and auditor) before running
it on the load generator (which sends `Origin: "sync"`) and before turning on
`SendOrigin` and `RecordOrigin`, which the next release does by default, and
`AnswerDigest` with them. Terraform has one pin for the nodes and the load
generator, so this is the order in which they are restarted onto it. A front
door of the release before refuses a settle that states an origin, whatever the
two switches say. On rollback, first stop every sender of an origin, before any front door goes
back:

1. stop the load generator, and leave it stopped until the nodes are back. One
   put back to the readers' release still states an origin; one from before it
   states none, but refuses an answer that has a `digest` and sends its settle
   again, so that one starts only once `AnswerDigest` is off on every node too
   (above);
2. set `TR_FASTPATH_FULL_RECORD` to false on the routers of every region
   (`scripts/deploy/rollout.sh`, and with it the test that holds the line there,
   `test_setting_defaults_false_and_rollout_turns_it_on`), then deploy the settle
   drain, which keeps its copied value until then;
3. check that no revision with the setting on still serves, of the routers in
   any region or of `trusted-router-settle-drain` in `us-central1`, and that the
   revisions before have drained away. A drain still sending origins to a front
   door that went back has its settles refused and parked;
4. have the gateways send no origin.

Then turn
`SendOrigin` and `RecordOrigin` off before rolling back any reader, and keep
auditors on a release that reads `origin`, `began` and `acked` while any settle
record carrying them may still be unread.

## Turning the edge on

The edge (`docs/design/fast-admission-enclave-direct.md`, E1) runs on a
node whose instance metadata names `fastpath-edge-upstream` and
`fastpath-edge-token-secret` (`infra/fastpath.tf`); the startup script
reads both when it runs and passes `-edge-address`, `-edge-upstream` and
`-edge-token-secret` to the unit. The pinned release must know those
flags (the edge role, #1859, and its health answer, #1875); an earlier
release refuses them and the node stays stopped, which
`tests/test_fastpath_p1.py` holds the pin to. A read of the metadata that
fails, or one attribute without the other, stops the startup script with
the reason in the journal: a new node stays stopped; a rebooted node
keeps the unit it had, since systemd starts it from disk before the
script runs. The token is a secret version pinned by its number, the
only form the node reads. It is the enclaves' credential, held in their
running clients, and the control plane reads its latest version: a
rotation is the control plane's procedure, and the enclaves carry the
new token before anything requires it. The pin in `infra/fastpath.tf`
moves to the new version only then, and each node takes it in turn, the
other serving: mark it leaving, wait for its leases and for the balancer
to turn away (below), stop the unit and only then reset it, and restart
the unit as "Taking a pinned release" does (its step 2 says why the stop), since a reset alone leaves the unit systemd started from
disk running with the old argument; the running argument is read from
the process
(`tr -d '\0' < /proc/$(systemctl show -p MainPID --value fastpath)/cmdline`)
and must name the new version before the next node is touched.

Once a route sends the enclave's calls to the edge, a node marked
leaving still answers them until the balancer sees its health answer
turn 503 and its last proxied request ends: `fastpathctl node` exiting 0
says the node owns no lease, not that its edge is quiet. Before a reset
or a stop, wait for `gcloud compute backend-services get-health
tr-fastpath-edge-backend --global` to report the node `UNHEALTHY` and
then the authorize route's timeout (24 s) more.

A node keeps the startup script it was created with (`ignore_changes` in
`infra/fastpath.tf`; a script change is not drift, so which script a
node runs is read from the instance, `gcloud compute instances describe
NODE --format='value(metadata.startup-script)'`, against the template),
so the script that reads the attributes reaches the fleet as every
change does: a node added under a new name, which starts
first, then the old one marked leaving, drained and removed, as "For
each node replaced" says, one at a time, the other serving throughout. When a
node is replaced or added under a new name during a settle-weight step
("Raising the settle route weight", step 5), once the old node has drained and
is removed, restart a serving node once more by "Taking a pinned release"'s
leave and restart (the other node serving, the balancer saying `HEALTHY` of it
before and after) only once the retired node has written its last line, then
read the fresh `--start` pool at the first hour boundary at least five minutes
after that start, with `--nodes` naming only the nodes that serve, as for any
prescribed restart. A
same-name replacement of both nodes in one apply would leave admitted
requests no serving front door to settle through. The pilot's watches
and its audit loop run from a node's disk (`fastpath-p1.md`,
`fastpath-watch.md`); their scripts are kept in
`scripts/fastpath/pilot/`. Move them before the old node is drained:

1. Copy both scripts to the new node's `/var/tmp`.
2. For each workspace the old node watches, check that its watch still
   runs (`ps -eo pid,etime,user,args | grep fastpathwatch` on the old
   node) and that the workspace is on (`fastpathctl -database $DB status
   WS` prints `"Enabled":true`, and exits 3, as it does for any workspace
   that is on). The script turns its workspace on, so a
   workspace a watch tripped, or an operator turned off, is not watched
   again this way: `fastpath-turn-off.md` says what follows a stop.
3. Start the watch on the new node as root, its log beside it (a `nohup`
   inside `gcloud compute ssh --command` dies with the session), FUNDED the
   workspace's current `SUM(total_credits)` (a stale value fails the
   audit, and the script stops before turning anything on) and MAX_SPEND
   counted from the watch's own start:

   ```bash
   sudo setsid -f bash -c "cd /var/tmp && ./pilot-watch-ws.sh WS FUNDED MAX_SPEND > pilot-watch-WS8.log 2>&1 < /dev/null"
   ```

   and check its log says `audit-before exit 0` and `enable exit 0`.
4. Only then stop the old node's watch process itself, not its script (a
   SIGTERM to the script's bash leaves its `fastpathwatch` running):
   `sudo kill -TERM PID` with the `fastpathwatch` process's ID from step
   2. A watch stopped so exits without turning its workspace off, and its
   script runs its closing audit.
5. Start `pilot-audit-hourly.sh` on the new node the same way (`sudo
   setsid -f bash -c "cd /var/tmp && ./pilot-audit-hourly.sh < /dev/null
   > /dev/null 2>&1"`), then stop the old node's loop.

After a node with the edge serves: run the infrastructure apply once more
so its edge instance group lists it, then check the balancer's view
(`gcloud compute backend-services get-health tr-fastpath-edge-backend
--global`) says `HEALTHY` for it before any route sends traffic to it.
The way back is the route (`infra/control_lb_url_map.tf`), never the
attributes: a reset leaves the unit systemd started from disk running
with its old arguments, as "Taking a pinned release" explains for the
binary.

## Raising the edge route weight

`fastpath_edge_route_weight` (`infra/fastpath_edge_backend.tf`) is the
share of every enclave's authorize that the control balancer's url map
sends through the edge; the rest keeps going to the control plane
directly. It moves one step at a time, `1 -> 5 -> 50 -> 100`, each step
a one-line change whose plan is `0 to add, 1 to change, 0 to destroy`
(the url map only; the route's 24 s timeout in
`infra/control_lb_url_map.tf` is untouched). The steps are wide because
the edge only proxies until stage I2 and the decide shadow's sample grows
with the share: at 5 it compares a few hundred requests a day, at 50 a
few thousand. What the share changes is retry exposure: the enclave
makes up to three attempts (two retries) at authorize within 28 s, and
the weighted split picks a backend per attempt without failing over, so
all three reaching the edge backend is the share cubed, 0.01% of
requests at 5 and 12.5% at 50; such a request fails only if each attempt
also lands on a node that is unhealthy in the seconds before the health
check (every 5 s, two failures) takes it out of the backend. The gates
below read that as 5xx on the edge backend. The split is global: the edge's nodes and their upstream
are in us-central1 only, so that share of European and Asian enclaves'
authorizes crosses to us-central1 while the weight holds.

Gates, read after 1 h and again after 24 h at the new weight, against the
same hours at the previous one, read from the balancer's metrics
(`loadbalancing.googleapis.com/https/request_count` and
`https/backend_latencies`, grouped by `backend_name`,
`response_code_class` and `proxy_continent`):

- Hard: no `500`-class rows on the edge backend beyond control's own
  authorize 5xx rate in the same hours.
- Latency, edge against control's authorize route in the same window
  and the same proxy continent: edge p50 within 1.2x control's p50, edge
  p99 within 1.5x control's p99.
- Request counts on the edge backend rise about in proportion to the
  weight; both nodes `HEALTHY`; no `TR Fast path` alert; the decide
  shadow's `dropped` stays 0.

At 100 control's authorize route has no direct requests of its own in the
window, so the step to 100 reads control's side from before the step: its
authorize 5xx rate and its p50 and p99 by proxy continent over the same
hours of the day before, at 50 (the 1 h read against the same hour 24 h
earlier, the 24 h read against the 24 h before the step). The edge's own
read at 50 over those hours is beside it, so a change in the edge and a
change in the day's traffic are told apart.

A gate failing means the previous weight (or 0, which is R0), the same
one-line change merged and applied; the balancer takes it at once. Keep
the shadow's comparison counts from before the step apart from those
after it.

## Raising the settle route weight

`fastpath_edge_settle_weight` (`infra/fastpath_edge_backend.tf`) is the
share, in percent, of the enclave's unversioned `/internal/gateway/settle`
calls that the control load balancer sends through `tr-fastpath-edge-backend`.
The remainder stays on `trusted-router-control-terminal-c1-backend`, never on
the multi-region `trusted-router-control-backend`, because only some regions
accept `async-v1`. `/v1/internal/gateway/settle`, both heartbeats, and both
refunds stay on the plain `trusted-router-control-terminal-c1-backend` rule.
Both sides of the split serve from `us-central1`, so raising this weight
moves no settle across regions.

Follow step 10 of `docs/design/fast-admission-terminals.md` (section 5.1 and
section 8) in strict order. Do not raise `fastpath_edge_settle_weight` above
`0` until steps 1 through 4 are complete.

The step comes as two changes, and the second is not merged before the first
has rolled out, since each rolls out by itself as soon as it is merged
(`deploy-production.yml` for the routers and the scripts, `infra-apply.yml`
for `infra/`, whatever else has or has not happened):

1. Everything but the route: Go (steps 1 and 3 below), the router's policy
   fields (step 2), which publish nothing until their setting is on, and what
   watches the route (step 4, up to "Before applying"): the watchdog, the URL
   map script, the 5xx gate, the alert, and both backends' request logs kept
   in full for what fails. These read the map as it is today and as it will
   be.
2. The route itself, at weight 0 (`infra/control_lb_url_map.tf` and
   `fastpath_edge_settle_weight`; the rest of step 4). Merged only once the
   first change's deploy has ended in every region, its alert has been
   reconciled and its infra applied: the route's 24 s holds for every settle
   from its apply on, also at weight 0, and nothing before the first change
   pages or fails a deploy for a settle that the balancer cut off there.

### 1. Go on every node

Pin and roll out the Go release that accepts `fastpath_edge_settles` in the
signed edge policy, prices marked settles beside Python, and raises
`Stopping` (`fastpath/internal/service/service.go`) past the 24 s settle
route timeout. Use "Pinning a release" and "Taking a pinned release" below,
one node at a time, with the other serving.

Before starting:

- Verify the release's `SHA256SUMS` and `fastpath` digests in
  `gs://tr-fastpath-releases-quill-cloud-proxy/fastpath/COMMIT/`.
- Confirm every serving node reports `HEALTHY`:

  ```bash
  gcloud compute backend-services get-health tr-fastpath-edge-backend --global --project=quill-cloud-proxy
  ```

After each node rolls:

- Confirm `/opt/fastpath/release` names the pinned commit and the running
  process matches `/opt/fastpath/fastpath`:

  ```bash
  cat /opt/fastpath/release
  sudo sha256sum /proc/$(systemctl show fastpath -p MainPID --value)/exe /opt/fastpath/fastpath
  ```

- Confirm the node serves and the balancer sees it `HEALTHY`:

  ```bash
  fastpathctl -database projects/quill-cloud-proxy/instances/trusted-router-nam6/databases/trusted-router node ADDRESS
  gcloud compute backend-services get-health tr-fastpath-edge-backend --global --project=quill-cloud-proxy
  ```

### 2. The router's policy fields

Deploy the control-plane change (`scripts/deploy/rollout.sh` via
`.github/workflows/deploy-production.yml`) that turns on
`TR_FASTPATH_EDGE_SETTLES=true` (leaving `TR_FASTPATH_EDGE_SETTLE_WORKSPACES`
empty and `TR_FASTPATH_EDGE_SETTLE_PERCENT=0` so Go only compares beside
Python during step 10) and stops tying `decide_route` to hosted decide.

Before deploying:

- Confirm step 1 is complete on every fast-path node. The edge policy parser
  refuses unknown fields, so publishing `fastpath_edge_settles` before every
  node runs the reader release breaks policy refreshes on older nodes.

After deploying:

- Confirm every region serves the new `trusted-router` revision:

  ```bash
  gcloud run services describe trusted-router --region=REGION --project=quill-cloud-proxy --format='value(status.traffic)'
  ```

- Confirm clean policy polls on the nodes (`fastpath_journal` has no policy
  parse errors) and no open `TR Fast path` alert.

### 3. Every node stops after its requests

A settle may take 24 s, so a node that stops waits longer than that for its requests
(`Stopping`), its unit for longer than that (`TimeoutStopSec`), and the balancer
drains it for as long. A running node keeps the startup script it was made with
(`ignore_changes = [metadata_startup_script]` in `infra/fastpath.tf`), so the unit's
part came with the nodes made for step 8 (19 and 20). Confirm it on each node that
serves, and replace one that says less, as 17 and 18 were:

```bash
systemctl show fastpath -p TimeoutStopUSec
gcloud compute backend-services describe tr-fastpath-edge-backend --global --project=quill-cloud-proxy --format='value(connectionDraining.drainingTimeoutSec)'
```

Both are a minute (`1min`, `60`).

### 4. The watchdog, the URL map script, alerts, and the zero-weight route

Deploy the control-plane scripts that read the split route and edge settle
5xx before applying the split URL map:

- `scripts/deploy/watchdog.py` (reads both sides of the settle split in
  `us-central1` from the live URL map and `infra/`).
- `scripts/deploy/service_surface_url_map.py` (preserves the live settle
  split pair verbatim once applied while still accepting the six-path plain
  rule between merge and apply).
- `scripts/deploy/assert_no_billing_5xx.sh` and
  `scripts/deploy/billing_5xx_lease_headroom.py` (count edge-originated and
  balancer-originated settle 5xx on `tr-fastpath-edge-backend`, excluding
  Cloud Run 5xx passed on by the edge).
- `scripts/deploy/gateway-alerts/billing-5xx.yaml` (reconciled live via
  `bash scripts/deploy/gateway_reliability.sh --apply` or
  `.github/workflows/gateway-reliability.yml`).

Before applying the zero-weight route in `infra/control_lb_url_map.tf`:

- Confirm `fastpath_edge_settle_weight = 0` in `infra/fastpath_edge_backend.tf`
  and `terminal_c1_route_enabled = true` in `infra/control_terminal_backend.tf`.
- Confirm `"TR Gateway: billing path 5xx"` has been reconciled with the
  `tr-fastpath-edge-backend` settle clause.
- Check live Cloud Armor 429s and per-IP request rates on
  `tr-fastpath-edge-backend` against the 12,000 requests/min per-IP limit
  (`google_compute_security_policy.legacy_edge`, rule 1150 in
  `infra/cloud_armor.tf`):

  ```bash
  gcloud logging read \
    'resource.type="http_load_balancer" AND resource.labels.backend_service_name="tr-fastpath-edge-backend" AND httpRequest.status=429' \
    --project=quill-cloud-proxy --freshness=1h --limit=50 \
    --format='table(timestamp,httpRequest.remoteIp,httpRequest.requestUrl,jsonPayload.statusDetails)'
  ```

After `infra-apply.yml` applies the route (plan: `0 to add, 1 to change, 0 to destroy`
on `google_compute_url_map.control`, removing `/internal/gateway/settle` from
rule 4 and appending the weighted settle rule at index 7):

- Read back the live URL map and confirm `/v1/internal/gateway/settle`, both
  heartbeats, and both refunds stay on the plain
  `trusted-router-control-terminal-c1-backend` rule, while
  `/internal/gateway/settle` has `routeAction.timeout.seconds = 24` and
  weights `100` on `trusted-router-control-terminal-c1-backend` and `0` on
  `tr-fastpath-edge-backend` (never `trusted-router-control-backend`):

  ```bash
  gcloud compute url-maps describe trusted-router-control-map --global --project=quill-cloud-proxy --format=json
  ```

- Confirm zero balancer timeout (504 `backend_timeout`), other
  balancer-generated 5xx, or edge 502 entries appear for
  `/internal/gateway/settle` on either backend. At weight `0` all unversioned
  settles still go to `trusted-router-control-terminal-c1-backend`, so reading
  both backends catches a 24 s `backend_timeout` there too. A nonzero exit of
  the read is a failed read; if 50 rows are returned, rerun in smaller windows
  so nothing is cut off by the limit:

  ```bash
  gcloud logging read \
    'resource.type="http_load_balancer" AND (resource.labels.backend_service_name="tr-fastpath-edge-backend" OR resource.labels.backend_service_name="trusted-router-control-terminal-c1-backend") AND httpRequest.status>=500 AND httpRequest.requestUrl=~"^https?://[^/?#]+/internal/gateway/settle([?].*)?$"' \
    --project=quill-cloud-proxy --freshness=1h --limit=50 \
    --format='table(timestamp,resource.labels.backend_service_name,httpRequest.status,jsonPayload.statusDetails,httpRequest.latency,trace)'
  ```

### 5. Steps of the weight

Raise `fastpath_edge_settle_weight` (`infra/fastpath_edge_backend.tf`) one
step at a time: `0 -> 1 -> 5 -> 50 -> 100`. Each step is a one-line change
merged and applied through `.github/workflows/infra-apply.yml`, whose plan is
`0 to add, 1 to change, 0 to destroy` on `google_compute_url_map.control`
with the 24 s route timeout untouched. A step to 100, or away from it, changes
two more things in place: it switches the policies **TR Fast path: no settle
compared** and **TR Fast path: settles answered and none compared** on or off
(`infra/fastpath_alerts.tf`). After a step to 100, confirm
that `logging.googleapis.com/user/fastpath_settle_compared` has a point later
than the apply: until then the absence policy watches nothing.

Before each step:

- Confirm every node is `HEALTHY` in `tr-fastpath-edge-backend`.
- Confirm no incident is open (and at every read below, none is open or opened
  during the span) for any policy whose name begins `TR Fast path`, plus
  `TR Gateway: settle unavailable surge`,
  `TR Gateway: billing path 5xx`, and
  `TR Gateway: settle 503 not marked retryable`.
- Confirm that the step leaves room under the edge's request ceiling. Cloud
  Armor throttles one source past 12,000 requests a minute on
  `tr-fastpath-edge-backend` (rule 1150 in `infra/cloud_armor.tf`), and at
  weight 100 a source's settles are added to its authorizes there. The
  balancer's metrics do not tell paths or sources apart, so the check is of
  more than is needed: the busiest minute of the last day, of every request
  to either backend from every source, is under half the ceiling:

  ```bash
  (
    umask 077
    work="$(mktemp -d)" || exit 1
    trap 'rm -rf "$work"' EXIT
    (set -o pipefail; gcloud auth print-access-token > "$work/token.txt") || exit 1
    test -s "$work/token.txt" || exit 1
    token="$(tr -d '\r\n' < "$work/token.txt")" || exit 1
    test -n "$token" || exit 1
    start_time="$(python3 -c 'import datetime as d; print((d.datetime.now(d.timezone.utc) - d.timedelta(hours=24)).strftime("%Y-%m-%dT%H:%M:%SZ"))')" || exit 1
    end_time="$(python3 -c 'import datetime as d; print(d.datetime.now(d.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))')" || exit 1
    : > "$work/ceiling_pages.jsonl"
    page_token=""
    while :; do
      page_args=()
      if [ -n "$page_token" ]; then
        page_args=(--data-urlencode "pageToken=${page_token}")
      fi
      (set -o pipefail; curl -fsS -G -H "Authorization: Bearer ${token}" \
        https://monitoring.googleapis.com/v3/projects/quill-cloud-proxy/timeSeries \
        --data-urlencode 'filter=metric.type="loadbalancing.googleapis.com/https/backend_request_count" AND resource.labels.backend_target_name=one_of("tr-fastpath-edge-backend","trusted-router-control-terminal-c1-backend")' \
        --data-urlencode "interval.startTime=${start_time}" \
        --data-urlencode "interval.endTime=${end_time}" \
        --data-urlencode 'aggregation.alignmentPeriod=60s' \
        --data-urlencode 'aggregation.perSeriesAligner=ALIGN_SUM' \
        --data-urlencode 'aggregation.crossSeriesReducer=REDUCE_SUM' \
        ${page_args[@]+"${page_args[@]}"} > "$work/page.json") || exit 1
      (set -o pipefail; jq -se 'length == 1 and (.[0] | type == "object") and (.[0] | ((has("executionErrors") | not) or .executionErrors == []) and ((has("unreachable") | not) or .unreachable == []) and ((has("nextPageToken") | not) or (.nextPageToken | type == "string")) and ((has("timeSeries") | not) or (.timeSeries | type == "array")))' "$work/page.json" >/dev/null) || exit 1
      (set -o pipefail; jq -c '.' "$work/page.json" >> "$work/ceiling_pages.jsonl") || exit 1
      page_token="$(jq -r '.nextPageToken // empty' "$work/page.json")" || exit 1
      [ -n "$page_token" ] || break
    done
    (set -o pipefail; jq -s '[.[].timeSeries[]?.points[].value.int64Value | tonumber] | max' "$work/ceiling_pages.jsonl") || exit 1
  ) || exit 1
  ```

  A nonzero exit is a failed read. Each Monitoring page must exit 0 and carry
  one JSON object whose `executionErrors` and `unreachable`, where there,
  are empty lists, whose `timeSeries`, where there, is a list, and whose
  `nextPageToken`, where there, is a string (an empty body, any other JSON
  value, a partial answer, or any of those fields of another kind fails the
  read before any page is added). It
  prints one number, under 6,000. At or above 6,000,
  the ramp stops: do not raise the weight.

Materiality: the gateway waits at most 2 s for a settle before it gives up,
finishes the answer, and retries the settle in the background
(`quill-cloud-proxy` `enclave-go/cmd/enclave/stage_d.go`,
`defaultSettleBeforeTerminal`), so a settle's latency is seen by the caller
only as a later end of an answer that has usually taken seconds, and a caller
that disconnects is not by itself the edge's failure. A settle is counted in
the span in which it ends. What the edge can do to a settle is counted whole,
by the edge's own totals (added, cut, unanswered, aborted, and Python's
status) and by the load balancer's failures to reach the edge, which the 10%
sample never drops, so no gate estimates a rate from samples. Python's answers
and time are its own on either path, since the edge passes the request through
(step 11, when the edge answers, has its own gates). Time before the edge's
handler is the load balancer's connection to a node, which the change does not
alter, and the gateway's 2 s wait bounds it for callers. At 100, nothing runs
beside the edge, and the gateway alerts named below read its failures. What
the gates must catch: any settle the edge itself fails, cuts, throttles or
leaves unanswered (stops the step); added time of more than 25 ms on more than
one settle in ten, more than 100 ms on more than one in a hundred, more than
250 ms on more than one in 500, or more than a second on more than one; the
load balancer's configured settle route weights matching the step's weight (no
measured traffic share); and any difference in the comparison. Money is held
by the comparison (`differs` 0) and the hard gate. Smaller differences are not
what the gates are for.

Hold weight `0` for an hour (at weight `0`, only `hard`, configured weight,
node health, and alerts are read). Read `hard` and `comparison` (`--scope
hour`, with `--compare` at every positive weight) for every hour without a gap
from the first step's start through weight `100`, the hour that holds an apply
included, no sooner than five minutes after the hour's end once every
process's closing comparison line at or after `E + 5 minutes` has landed (a
settle starting just before `E` can run for the 24 s route timeout plus log
ingestion, and a comparison retry can wait four minutes before writing its
difference). Wait at least five minutes after the read's end (the wide end on a
pool or closing read) before fetching load balancer logs for any read; each load
balancer file records `fetched` when its fetch began, and the script refuses any
file without `fetched` or fetched earlier than five minutes after the earlier of
the file's end and the read's end. One account on one machine runs the rollout from the repository root (`cd` to
the repository root and invoke `scripts/fastpath/settle_weight_gate.py` by its
repository path), while `$HOME/.tr-settle-weight` holds only state, keeping
every state file of steps 5 and 6 (`ramp.txt`, `way_back.txt`, `handoff.txt`,
`last_hour_end.txt`, `last_pool_end.txt`, `restart_journal.json`,
`configured_weight.txt`, and the hourly `edge_lb_${tag}.json` and
`other_lb_${tag}.json` files) under one fixed full path in
`$HOME/.tr-settle-weight` (made with `mkdir -p` by the first command that
writes there), so which checkout of the repository you run from does not
matter.
Record the end of each completed hour read in
`$HOME/.tr-settle-weight/last_hour_end.txt` and pass it as `--previous-end` to
the next hour read (omit `--previous-end` only on the first hour of the first
step, on the first hour after a way back, and on the first hour after a
prescribed restart). At every positive
weight (`1`, `5`, `50`, `100`), record the start (`A0`) and completion (`A1`)
of the weight's apply and read the step's pool (`--scope pool --applied A0,A1
--end E`, from the apply through the latest completed hour's end `E`, once `E`
is past `A1 + 5 minutes`). A weight's latency is read by the times of its own
apply (`A0`, `A1`) and of the next weight's apply (`B0`, `B1`), not by hour
boundaries, with a five-minute margin `P` for the load balancer to take up a
weight: overages (passes over 25 ms, 100 ms, 250 ms, and 1 s, the wide,
conservative count) are read over every pass that could have gone at the
weight, from `A0` to `B1 + 5 minutes` for a closing read and from `A0` to `E`
for any other pool read; the minimum count and proportional allowances (the
narrow count) are read over the passes certainly at the weight, from
`A1 + 5 minutes` to `B0` for a closing read and from `A1 + 5 minutes` to `E`
otherwise. So the minutes after an apply count in both pools' overages and in
neither pool's count, and a first positive weight after weight `0` is covered
from its own apply. When raising from a positive weight (`1`, `5`, or `50`),
read the step before it once more as a closing pool read (`--scope pool
--closing --applied A0,A1 --next-applied B0,B1`, or `--start S
--restart-journal "$HOME/.tr-settle-weight/restart_journal.json" --release
COMMIT` in place of `--applied A0,A1` after a prescribed restart, where
`COMMIT` is the 40-hex release the roll took, read from `fastpath_release` in
`infra/fastpath.tf` on the commit that pinned it, with `--weight` set to the
step it closes and `--configured-weight` read live at the next weight now
held): its `added` must still be met (its `count` already is), and when
`--compare` is omitted its `--journal` read is run no earlier than `E + 7
minutes` (where `E` is `B1 + 5 minutes`) and covers through `E + 7 minutes` so
every active process's closing settles line at or after `E + 5 minutes` has
landed. A missed closing read is a
failed read of the step it closes, with the same way back from the weight now
held as any missed pool read (section 6); an undecided closing read (neither
met nor missed) exits `5` at once for a person to decide. Record the closing
report's `end` (`B1 + 5 minutes`) in `$HOME/.tr-settle-weight/last_pool_end.txt`
and its `next_weight` and `next_applied` (`next_weight,B0,B1`) in
`$HOME/.tr-settle-weight/handoff.txt` beside
`$HOME/.tr-settle-weight/last_hour_end.txt`, and pass them as `--previous-end`
and `--handoff` on every apply pool read of the next weight (both are required
on apply pools at weights `5`, `50`, and `100`, closing reads included; on a
fresh `--start` pool after a prescribed restart at weights `5`, `50`, and
`100`, closing reads included, pass `--handoff` without `--previous-end` so the
restart line is verified to fall at or after `B1 + 5 minutes` when the weight
was surely held and passes from an earlier weight cannot count toward the pool;
both are refused on the first step's pool and on weight `1`'s pool after weight
`0`, whether `--applied` or `--start`, because weight `0` sends the edge no
settles). When applying weight `1` after weight `0`, record its apply start and
completion (`R0,R1`, the same two times as weight `1`'s `--applied`) to
`$HOME/.tr-settle-weight/ramp.txt`, and pass
`--ramp "$(cat "$HOME/.tr-settle-weight/ramp.txt")"` on every positive-weight
`--scope pool` and closing read so evidence from before a way back cannot count
toward a later ramp. Pass `--way-back "$HOME/.tr-settle-weight/way_back.txt"`
on every `--scope pool` read (weight `0` and closing reads included) and every
`--scope hour` read at every weight as well so no pool or hour from before a
way back can be read after it. For example, if weight `5` applied from
`10:20:00Z` to `10:20:30Z` and weight `50` applied from `11:20:00Z` to
`11:20:30Z`, weight `5`'s closing read takes overages over `[10:20:00Z,
11:25:30Z)` and counts and proportional allowances over `[10:25:30Z,
11:20:00Z)`, while weight `50`'s pool read to `13:00:00Z` takes overages over
`[11:20:00Z, 13:00:00Z)` and counts and proportional allowances over
`[11:25:30Z, 13:00:00Z)`; passes in `[11:20:00Z, 11:25:30Z)` count in both
pools' overages and in neither pool's count, passes from `11:25:30Z` onward
(such as one at `11:40` and another at `12:20`) belong only to weight `50`,
and fast passes after `11:20:00Z` do not raise weight `5`'s allowances. At the
step's apply and at every read, read the live settle route weights from
`trusted-router-control-map`, each backend's load balancer request logs
(`tr-fastpath-edge-backend` and
`trusted-router-control-terminal-c1-backend`), the nodes' journal totals and
systemd start lines, and the comparison journal with the gcloud blocks below,
and run `scripts/fastpath/settle_weight_gate.py`. A nonzero exit of any read
is a failed read.

Configured settle route weight read (run at apply and at every read; describes
`trusted-router-control-map`, confirms every gateway host in `hostRules` maps
to `trusted-router-service-surfaces`, confirms the `/internal/gateway/settle`
rule in `trusted-router-service-surfaces` keeps the 24 s timeout and splits
100 total weight between the exact global backend services
`projects/quill-cloud-proxy/global/backendServices/tr-fastpath-edge-backend`
and
`projects/quill-cloud-proxy/global/backendServices/trusted-router-control-terminal-c1-backend`
in this project, refusing any other project or regional backend, removing any
previous `$HOME/.tr-settle-weight/configured_weight.txt` first and writing the
edge's configured weight there only when the read succeeds):

```bash
(
  mkdir -p "$HOME/.tr-settle-weight" || exit 1
  rm -f "$HOME/.tr-settle-weight/configured_weight.txt" || exit 1
  work="$(mktemp -d)" || exit 1
  trap 'rm -rf "$work"' EXIT
  (set -o pipefail; gcloud compute url-maps describe trusted-router-control-map \
    --global --project=quill-cloud-proxy --format=json > "$work/url_map.json") || exit 1
  python3 - "$work/url_map.json" "$HOME/.tr-settle-weight/configured_weight.txt" <<'PY' || exit 1
import json, os, sys
with open(sys.argv[1], encoding="utf-8") as handle:
    data = json.load(handle)
matcher_name = "trusted-router-service-surfaces"
gateway_domains = ("trustedrouter.com", "allyrouter.com", "uptimerouter.com")
gateway_hosts = {
    "trustedrouter.com", "eu.trustedrouter.com", "allyrouter.com", "uptimerouter.com",
    "www.trustedrouter.com", "www.allyrouter.com", "www.uptimerouter.com",
    "status.trustedrouter.com", "status-us.trustedrouter.com", "status-eu.trustedrouter.com",
    "status.allyrouter.com", "status.uptimerouter.com",
    "trust.trustedrouter.com", "trust.allyrouter.com", "trust.uptimerouter.com",
}
host_rules = data.get("hostRules")
if not isinstance(host_rules, list) or not host_rules:
    raise SystemExit("hostRules missing or empty")
host_matchers = {}
for rule in host_rules:
    if not isinstance(rule, dict):
        raise SystemExit(f"invalid hostRule: {rule!r}")
    pm = rule.get("pathMatcher")
    hosts = rule.get("hosts")
    if not isinstance(pm, str) or not pm or not isinstance(hosts, list) or not hosts:
        raise SystemExit(f"invalid hostRule: {rule!r}")
    for raw_host in hosts:
        if not isinstance(raw_host, str) or not raw_host:
            raise SystemExit(f"invalid host in hostRule: {raw_host!r}")
        host = raw_host.strip().lower().rstrip(".")
        if not host or host in host_matchers:
            raise SystemExit(f"empty or duplicate hostRule host: {raw_host!r}")
        host_matchers[host] = pm
for host in sorted(gateway_hosts):
    if host_matchers.get(host) != matcher_name:
        raise SystemExit(f"gateway host {host!r} maps to {host_matchers.get(host)!r}, not {matcher_name!r}")
for host, pm in host_matchers.items():
    base = host.split(":", 1)[0].rstrip(".")
    if pm != matcher_name and (
        base == "*"
        or base in gateway_hosts
        or any(base == f"*.{d}" or base.endswith(f".{d}") for d in gateway_domains)
    ):
        raise SystemExit(f"gateway host rule {host!r} maps to {pm!r}, not {matcher_name!r}")
matchers = [m for m in data.get("pathMatchers", []) if m.get("name") == matcher_name]
if len(matchers) != 1:
    raise SystemExit("trusted-router-service-surfaces pathMatcher missing or duplicated")
rules = [r for r in matchers[0].get("pathRules", []) if "/internal/gateway/settle" in r.get("paths", [])]
if len(rules) != 1 or rules[0].get("paths") != ["/internal/gateway/settle"] or "service" in rules[0]:
    raise SystemExit("/internal/gateway/settle weighted rule missing or ambiguous")
action = rules[0].get("routeAction")
if not isinstance(action, dict):
    raise SystemExit("settle routeAction missing")
timeout = action.get("timeout") or {}
nanos = timeout.get("nanos", 0)
if str(timeout.get("seconds")) != "24" or type(nanos) is not int or nanos != 0:
    raise SystemExit(f"unexpected settle route timeout: {timeout!r}")
weighted = action.get("weightedBackendServices")
if not isinstance(weighted, list) or len(weighted) != 2:
    raise SystemExit("settle weightedBackendServices must have two entries")
project = "quill-cloud-proxy"
edge_path = f"projects/{project}/global/backendServices/tr-fastpath-edge-backend"
terminal_path = f"projects/{project}/global/backendServices/trusted-router-control-terminal-c1-backend"
allowed_prefixes = (
    "",
    "https://www.googleapis.com/compute/v1/",
    "https://compute.googleapis.com/compute/v1/",
)
by_backend = {}
for item in weighted:
    # The API leaves a weight of 0 out of what it answers.
    if not isinstance(item, dict) or set(item) | {"weight"} != {"backendService", "weight"}:
        raise SystemExit(f"invalid weightedBackendServices entry: {item!r}")
    raw_backend = item["backendService"]
    weight = item.get("weight", 0)
    canonical = None
    if isinstance(raw_backend, str):
        for prefix in allowed_prefixes:
            if raw_backend.startswith(prefix):
                candidate = raw_backend[len(prefix):]
                if candidate in (edge_path, terminal_path):
                    canonical = candidate
                    break
    if canonical is None or canonical in by_backend or type(weight) is not int or not 0 <= weight <= 100:
        raise SystemExit(f"invalid weightedBackendServices entry: {item!r}")
    by_backend[canonical] = weight
if set(by_backend) != {edge_path, terminal_path} or sum(by_backend.values()) != 100:
    raise SystemExit(f"unexpected settle weighted backends: {by_backend!r}")
out_path = sys.argv[2]
tmp_path = out_path + ".tmp"
with open(tmp_path, "w", encoding="utf-8") as handle:
    handle.write(f"{by_backend[edge_path]}\n")
os.replace(tmp_path, out_path)
PY
) || exit 1
```

Ramp record (run once when applying weight `1` after weight `0`, writing that
apply's start and completion `R0,R1` atomically to
`$HOME/.tr-settle-weight/ramp.txt`; refuses without writing if
`$HOME/.tr-settle-weight/way_back.txt` exists and `R0` is not after its
recorded UTC time `W0`; evidence from before a way back must not count toward
a later ramp). A ramp whose weight `1` was applied before this record existed
is recorded once, before its first pool read, by running this same ramp record
with `RAMP` set to that weight-1 apply's start and completion (`R0,R1`), taken
the same way as any apply's `A0,A1` (the start and completion of the infra
apply that set the weight):

```bash
(
  mkdir -p "$HOME/.tr-settle-weight" || exit 1
  ramp="${RAMP:?set RAMP to R0,R1, the start and completion of the weight 1 apply}"
  python3 - "$ramp" "$HOME/.tr-settle-weight/ramp.txt" "$HOME/.tr-settle-weight/way_back.txt" <<'PY' || exit 1
import datetime as d, os, re, sys
raw, out_path, way_back_path = sys.argv[1], sys.argv[2], sys.argv[3]
parts = raw.split(",")
if len(parts) != 2:
    raise SystemExit("RAMP must have the form R0,R1")
ts_re = re.compile(r"^([0-9]{4}-[0-9]{2}-[0-9]{2})T([0-9]{2}:[0-9]{2}:[0-9]{2})(?:\.([0-9]{1,3}))?(?:Z|\+00:00)$")
epoch = d.datetime(1970, 1, 1, tzinfo=d.timezone.utc)
def parse_utc_ms(item, label):
    m = ts_re.fullmatch(item)
    if not m:
        raise SystemExit(f"{label} is not a UTC ISO time: {item!r}")
    try:
        base = d.datetime.fromisoformat(f"{m.group(1)}T{m.group(2)}+00:00")
    except ValueError as exc:
        raise SystemExit(f"{label} is not a valid UTC ISO time: {item!r}") from exc
    delta = base - epoch
    return (delta.days * 86_400 + delta.seconds) * 1000 + int((m.group(3) or "").ljust(3, "0"))
parsed = [parse_utc_ms(item, "RAMP") for item in parts]
if parsed[1] < parsed[0]:
    raise SystemExit(f"RAMP end {parts[1]!r} is before start {parts[0]!r}")
if os.path.lexists(way_back_path):
    try:
        with open(way_back_path, encoding="utf-8") as handle:
            way_back_raw = handle.read().rstrip("\r\n")
    except (OSError, UnicodeDecodeError) as exc:
        raise SystemExit(f"cannot read {way_back_path}: {exc}") from exc
    way_back_ms = parse_utc_ms(way_back_raw, way_back_path)
    if parsed[0] <= way_back_ms:
        raise SystemExit(
            f"RAMP start {parts[0]!r} is not after way-back time {way_back_raw!r} in {way_back_path}"
        )
tmp = out_path + ".tmp"
with open(tmp, "w", encoding="utf-8") as handle:
    handle.write(f"{raw}\n")
os.replace(tmp, out_path)
PY
) || exit 1
```

Single-hour load balancer read (one hour per run; `HOUR` must have the form
`YYYY-MM-DDTHH:00:00Z`, and any other value exits `2` before reading the logs;
derives the query interval `[HOUR - 30 s, HOUR + 1 h)` exclusively from `HOUR`
so every request completing in `[HOUR, HOUR + 1 h)` within the 24 s route
timeout is fetched, records `fetched` as the UTC time when the fetch began
before reading the logs, and writes distinct JSON object files per hour and
backend, `$HOME/.tr-settle-weight/edge_lb_${tag}.json` and
`$HOME/.tr-settle-weight/other_lb_${tag}.json` (where `tag` is `HOUR` with its
colons removed), recording `backend`, `start`, `end`, `fetched`, and `entries`
even when `entries` is empty `[]`; any file holding 100,000 entries, missing
`fetched`, fetched too early or in the future, or with a mismatched recorded
backend or interval fails the read inside the script):

```bash
(
  hour="${HOUR-2026-12-22T10:00:00Z}"
  python3 -c 'import datetime as d, re, sys
h = sys.argv[1]
if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:00:00Z", h):
    sys.stderr.write(f"HOUR must have the form YYYY-MM-DDTHH:00:00Z, got {h!r}\n")
    sys.exit(2)
try:
    d.datetime.fromisoformat(h[:-1] + "+00:00")
except ValueError:
    sys.stderr.write(f"HOUR is not a valid UTC hour: {h!r}\n")
    sys.exit(2)' "$hour" || exit $?
  mkdir -p "$HOME/.tr-settle-weight" || exit 1
  tag="${hour//:/}"
  work="$(mktemp -d)" || exit 1
  trap 'rm -rf "$work"' EXIT
  lb_start="$(python3 -c 'import datetime as d, sys; t = d.datetime.fromisoformat(sys.argv[1].replace("Z", "+00:00")) - d.timedelta(seconds=30); print(t.strftime("%Y-%m-%dT%H:%M:%SZ"))' "$hour")" || exit 1
  lb_end="$(python3 -c 'import datetime as d, sys; t = d.datetime.fromisoformat(sys.argv[1].replace("Z", "+00:00")) + d.timedelta(hours=1); print(t.strftime("%Y-%m-%dT%H:%M:%SZ"))' "$hour")" || exit 1
  fetched="$(python3 -c 'import datetime as d; print(d.datetime.now(d.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))')" || exit 1
  (set -o pipefail; gcloud logging read "resource.type=\"http_load_balancer\"
    AND resource.labels.backend_service_name=\"tr-fastpath-edge-backend\"
    AND httpRequest.requestUrl=~\"^https?://[^/?#]+/internal/gateway/settle([?].*)?\$\"
    AND timestamp>=\"${lb_start}\" AND timestamp<\"${lb_end}\"" \
    --project=quill-cloud-proxy --limit=100000 --format=json > "$work/edge.json") || exit 1
  (set -o pipefail; jq -s --arg backend "tr-fastpath-edge-backend" --arg start "$lb_start" --arg end "$lb_end" --arg fetched "$fetched" \
    'if length == 1 and (.[0] | type == "array") then {backend: $backend, start: $start, end: $end, fetched: $fetched, entries: .[0]} else ("expected one JSON array\n" | halt_error(1)) end' \
    "$work/edge.json" > "$work/edge_out.json") || exit 1
  mv "$work/edge_out.json" "$HOME/.tr-settle-weight/edge_lb_${tag}.json" || exit 1
  (set -o pipefail; gcloud logging read "resource.type=\"http_load_balancer\"
    AND resource.labels.backend_service_name=\"trusted-router-control-terminal-c1-backend\"
    AND httpRequest.requestUrl=~\"^https?://[^/?#]+/internal/gateway/settle([?].*)?\$\"
    AND timestamp>=\"${lb_start}\" AND timestamp<\"${lb_end}\"" \
    --project=quill-cloud-proxy --limit=100000 --format=json > "$work/other.json") || exit 1
  (set -o pipefail; jq -s --arg backend "trusted-router-control-terminal-c1-backend" --arg start "$lb_start" --arg end "$lb_end" --arg fetched "$fetched" \
    'if length == 1 and (.[0] | type == "array") then {backend: $backend, start: $start, end: $end, fetched: $fetched, entries: .[0]} else ("expected one JSON array\n" | halt_error(1)) end' \
    "$work/other.json" > "$work/other_out.json") || exit 1
  mv "$work/other_out.json" "$HOME/.tr-settle-weight/other_lb_${tag}.json" || exit 1
) || exit $?
```

The three reads of the journal below take us-central1's nodes alone, by their
zone. Those are the nodes that the balancer sends to and that `--nodes` names.
In the span that it judges the gate refuses a line of any other node.

Journal read covering `S - 5 minutes` through `E + 3 minutes` (or through
`E + 7 minutes`, run no earlier than `E + 7 minutes`, on a closing pool read
without `--compare`), where `S` is
the earliest time read (`A0` on an apply pool, or `--start` on an hour or
restarted pool) and `E` is the overage end (`B1 + 5 minutes` on a closing
read, or `--end` otherwise) (includes `fastpath.service` pass totals, settle
totals, and `fastpath.settle_differs` lines together with systemd's
`Started fastpath.service` lines for `jsonPayload.UNIT="fastpath.service"`,
writes `${JOURNAL_OUT:-$HOME/.tr-settle-weight/journal.json}`; read
in disjoint windows and pass all files to `--journal` if a long pool approaches
100,000 entries):

```bash
(
  mkdir -p "$HOME/.tr-settle-weight" || exit 1
  (set -o pipefail; gcloud logging read "logName=\"projects/quill-cloud-proxy/logs/fastpath_journal\"
    AND resource.labels.zone:\"us-central1-\"
    AND ((labels.\"unit\"=\"fastpath.service\" AND (jsonPayload.MESSAGE:\"fastpath edge settle pass total: \" OR jsonPayload.MESSAGE:\"fastpath edge settles total: metric=edge_settles \" OR jsonPayload.MESSAGE=~\"^fastpath[.]settle_differs \")) OR (jsonPayload.UNIT=\"fastpath.service\" AND jsonPayload.MESSAGE:\"Started fastpath.service\"))
    AND timestamp>=\"${J_START:-2026-12-22T09:55:00Z}\" AND timestamp<\"${J_END:-2026-12-22T11:03:00Z}\"" \
    --project=quill-cloud-proxy --limit=100000 --format=json > "${JOURNAL_OUT:-$HOME/.tr-settle-weight/journal.json}") || exit 1
) || exit 1
```

Restart journal read for a fresh `--start S` pool after a prescribed restart,
covering `[S - 65 minutes, S - 5 minutes]` (selects systemd's
`Started fastpath.service` lines for `jsonPayload.UNIT="fastpath.service"` in
`fastpath_journal` so the script can verify
that `S` is the first hour boundary at least five minutes after a restart
naming `--release COMMIT` (read from `fastpath_release` in `infra/fastpath.tf`
on the commit that pinned the release the roll took), and at weights `5`,
`50`, and `100` that the restart came at or after `B1 + 5 minutes` from
`--handoff`, writes `$HOME/.tr-settle-weight/restart_journal.json`):

```bash
(
  mkdir -p "$HOME/.tr-settle-weight" || exit 1
  (set -o pipefail; gcloud logging read "logName=\"projects/quill-cloud-proxy/logs/fastpath_journal\"
    AND resource.labels.zone:\"us-central1-\"
    AND jsonPayload.UNIT=\"fastpath.service\" AND jsonPayload.MESSAGE:\"Started fastpath.service\"
    AND timestamp>=\"${RESTART_START:-2026-12-22T08:55:00Z}\" AND timestamp<=\"${RESTART_END:-2026-12-22T09:55:00Z}\"" \
    --project=quill-cloud-proxy --limit=100000 --format=json > "$HOME/.tr-settle-weight/restart_journal.json") || exit 1
) || exit 1
```

Comparison read covering `S - 5 minutes` through `E + 7 minutes` (past
`E + 5 minutes`, with `S` the earliest time read and `E` the overage end,
writes `${COMPARE_OUT:-$HOME/.tr-settle-weight/compare_journal.json}`; read in
disjoint windows and pass all files to `--compare` if a long pool approaches
100,000 entries):

```bash
(
  mkdir -p "$HOME/.tr-settle-weight" || exit 1
  (set -o pipefail; gcloud logging read "logName=\"projects/quill-cloud-proxy/logs/fastpath_journal\"
    AND resource.labels.zone:\"us-central1-\"
    AND labels.\"unit\"=\"fastpath.service\"
    AND (jsonPayload.MESSAGE:\"fastpath edge settles total: metric=edge_settles \" OR jsonPayload.MESSAGE=~\"^fastpath[.]settle_differs \")
    AND timestamp>=\"${CMP_START:-2026-12-22T09:55:00Z}\" AND timestamp<\"${CMP_END:-2026-12-22T11:07:00Z}\"" \
    --project=quill-cloud-proxy --limit=100000 --format=json > "${COMPARE_OUT:-$HOME/.tr-settle-weight/compare_journal.json}") || exit 1
) || exit 1
```

Evaluate the hour (`--scope hour`, reading `hard` and `comparison`), reading
the configured weight from `$HOME/.tr-settle-weight/configured_weight.txt`
written above, passing `--previous-end` from
`$HOME/.tr-settle-weight/last_hour_end.txt` (omit `prev_end` and
`--previous-end` only on the first hour of the first step, on the first hour
after a way back, and on the first hour after a prescribed restart, which also
takes `--restart-journal "$HOME/.tr-settle-weight/restart_journal.json"`; omit
`--compare` at weight `0`) and
`--way-back "$HOME/.tr-settle-weight/way_back.txt"`, and recording
the hour's end to `$HOME/.tr-settle-weight/last_hour_end.txt` once it exits `0`.
At every positive weight, also evaluate the step's pool (`--scope pool
--applied A0,A1 --end E`, or `--start S --restart-journal
"$HOME/.tr-settle-weight/restart_journal.json" --release COMMIT --end E` after
a prescribed restart, where `COMMIT` is the 40-hex release the roll took, read
from `fastpath_release` in `infra/fastpath.tf` on the commit that pinned it,
passing `--previous-end` from `$HOME/.tr-settle-weight/last_pool_end.txt` and
`--handoff` from `$HOME/.tr-settle-weight/handoff.txt`, where both are required
on apply pools at weights `5`, `50`, and `100`, closing reads included,
`--handoff` alone without `--previous-end` is required on fresh `--start` pools
at weights `5`, `50`, and `100`, closing reads included, so the restart is
verified to fall at or after `B1 + 5 minutes` when the weight was surely held,
and both are refused on the first step's pool and on weight `1`'s pool after
weight `0`, whether `--applied` or `--start`, with contiguous `HOUR=FILE`
entries covering the whole overage span to `--edge-lb` and `--other-lb`,
together with `--configured-weight`,
`--ramp "$(cat "$HOME/.tr-settle-weight/ramp.txt")"`,
`--way-back "$HOME/.tr-settle-weight/way_back.txt"`, the pool's `--journal`
starting at `A0 - 5 minutes` or `S - 5 minutes`, and optional `--compare`;
after applying the next weight `B0,B1`, run the step's closing pool read no
earlier than `E + 7 minutes` (with `E = B1 + 5 minutes` and `--journal`
covering `S - 5 minutes` through `E + 7 minutes` when `--compare` is omitted)
with `--scope
pool --closing --applied A0,A1 --next-applied B0,B1`, or `--start S
--restart-journal "$HOME/.tr-settle-weight/restart_journal.json" --release
COMMIT` after a prescribed restart, `--weight` set to the step it closes, and
`--configured-weight` at the next weight now held, recording its `end`
(`B1 + 5 minutes`) to `$HOME/.tr-settle-weight/last_pool_end.txt` and its
`next_weight` and `next_applied` (`next_weight,B0,B1`) to
`$HOME/.tr-settle-weight/handoff.txt` beside
`$HOME/.tr-settle-weight/last_hour_end.txt` once it exits `0`). In each command
below `NODES` names the nodes that served in the time read; without it that is
the pair that serves now:

```bash
(
  hour="${HOUR:-2026-12-22T10:00:00Z}"
  tag="${hour//:/}"
  hour_end="$(python3 -c 'import datetime as d, sys; t = d.datetime.fromisoformat(sys.argv[1].replace("Z", "+00:00")) + d.timedelta(hours=1); s = t.strftime("%Y-%m-%dT%H:%M:%S"); print(f"{s}.{t.microsecond // 1000:03d}Z" if t.microsecond else f"{s}Z")' "$hour")" || exit 1
  weight_val="$(cat "$HOME/.tr-settle-weight/configured_weight.txt")" || exit 1
  prev_end="$(cat "$HOME/.tr-settle-weight/last_hour_end.txt")" || exit 1
  python3 scripts/fastpath/settle_weight_gate.py \
    --weight "${WEIGHT:-50}" --configured-weight "$weight_val" \
    --start "$hour" --end "$hour_end" \
    --previous-end "$prev_end" \
    --way-back "$HOME/.tr-settle-weight/way_back.txt" \
    --scope hour --nodes "${NODES:-tr-fastpath-23,tr-fastpath-24}" \
    --edge-lb "${hour}=$HOME/.tr-settle-weight/edge_lb_${tag}.json" \
    --other-lb "${hour}=$HOME/.tr-settle-weight/other_lb_${tag}.json" \
    --journal "${JOURNAL_OUT:-$HOME/.tr-settle-weight/journal.json}" \
    --compare "${COMPARE_OUT:-$HOME/.tr-settle-weight/compare_journal.json}" || exit $?
  mkdir -p "$HOME/.tr-settle-weight" || exit 1
  printf '%s\n' "$hour_end" > "$HOME/.tr-settle-weight/last_hour_end.txt.tmp" && mv "$HOME/.tr-settle-weight/last_hour_end.txt.tmp" "$HOME/.tr-settle-weight/last_hour_end.txt"
) || exit $?
```

Closing pool read after applying the next weight (when `--compare` is omitted,
run the journal read above no earlier than `E + 7 minutes` covering
`S - 5 minutes` through `E + 7 minutes`, where `E` is `B1 + 5 minutes`, so for
the example below `J_START=2026-12-22T10:15:00Z` and
`J_END=2026-12-22T11:32:30Z`; always pass
`--ramp "$(cat "$HOME/.tr-settle-weight/ramp.txt")"` and
`--way-back "$HOME/.tr-settle-weight/way_back.txt"`;
omit `prev_end`, `handoff`, `--previous-end`, and
`--handoff` when closing weight `1`; on a restarted pool, use `--start S
--restart-journal "$HOME/.tr-settle-weight/restart_journal.json" --release
COMMIT` (where `COMMIT` is the 40-hex release the roll took, read from
`fastpath_release` in `infra/fastpath.tf` on the commit that pinned it) in
place of `--applied` and omit `prev_end` and `--previous-end`, keeping
`--handoff` at weights `5`, `50`, and `100` so the restart is verified to fall
at or after `B1 + 5 minutes`; records the closing report's `end` to
`$HOME/.tr-settle-weight/last_pool_end.txt` and its `next_weight,B0,B1` (from
`next_weight` and `next_applied`) to `$HOME/.tr-settle-weight/handoff.txt` only
on exit `0`):

```bash
(
  work="$(mktemp -d)" || exit 1
  trap 'rm -rf "$work"' EXIT
  applied="${APPLIED:-2026-12-22T10:20:00Z,2026-12-22T10:20:30Z}"
  weight_val="$(cat "$HOME/.tr-settle-weight/configured_weight.txt")" || exit 1
  prev_end="$(cat "$HOME/.tr-settle-weight/last_pool_end.txt")" || exit 1
  handoff="$(cat "$HOME/.tr-settle-weight/handoff.txt")" || exit 1
  test -f "$HOME/.tr-settle-weight/ramp.txt" && test -r "$HOME/.tr-settle-weight/ramp.txt" || exit 1
  read -r -a hours_arr <<< "${HOURS:-2026-12-22T10:00:00Z 2026-12-22T11:00:00Z}"
  [ "${#hours_arr[@]}" -gt 0 ] || exit 1
  edge_args=()
  other_args=()
  for h in "${hours_arr[@]}"; do
    tag="${h//:/}"
    edge_args+=("${h}=$HOME/.tr-settle-weight/edge_lb_${tag}.json")
    other_args+=("${h}=$HOME/.tr-settle-weight/other_lb_${tag}.json")
  done
  rc=0
  python3 scripts/fastpath/settle_weight_gate.py \
    --weight "${WEIGHT:-5}" --configured-weight "$weight_val" \
    --applied "$applied" \
    --closing --next-applied "${NEXT_APPLIED:-2026-12-22T11:20:00Z,2026-12-22T11:20:30Z}" \
    --previous-end "$prev_end" \
    --handoff "$handoff" \
    --ramp "$(cat "$HOME/.tr-settle-weight/ramp.txt")" \
    --way-back "$HOME/.tr-settle-weight/way_back.txt" \
    --scope pool --nodes "${NODES:-tr-fastpath-23,tr-fastpath-24}" \
    --edge-lb "${edge_args[@]}" \
    --other-lb "${other_args[@]}" \
    --journal "${JOURNAL_OUT:-$HOME/.tr-settle-weight/journal.json}" > "$work/report.json" || rc=$?
  if [ "$rc" -ne 0 ]; then
    cat "$work/report.json"
    exit "$rc"
  fi
  mkdir -p "$HOME/.tr-settle-weight" || exit 1
  python3 - "$work/report.json" "$HOME/.tr-settle-weight/last_pool_end.txt" "$HOME/.tr-settle-weight/handoff.txt" <<'PY' || exit 1
import json, os, sys
with open(sys.argv[1], encoding="utf-8") as handle:
    report = json.load(handle)
end = report.get("end")
next_weight = report.get("next_weight")
next_applied = report.get("next_applied")
if not isinstance(end, str) or not end:
    raise SystemExit("closing report missing end")
if type(next_weight) is not int or next_weight <= 0:
    raise SystemExit("closing report missing next_weight")
if (
    not isinstance(next_applied, list)
    or len(next_applied) != 2
    or not all(isinstance(x, str) and x for x in next_applied)
):
    raise SystemExit("closing report missing next_applied")
for path, line in (
    (sys.argv[2], end),
    (sys.argv[3], f"{next_weight},{next_applied[0]},{next_applied[1]}"),
):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as out:
        out.write(f"{line}\n")
    os.replace(tmp, path)
PY
  cat "$work/report.json"
) || exit $?
```

Pool read of the next weight (reads `--end` from
`$HOME/.tr-settle-weight/last_hour_end.txt`, which the hourly read writes on
success and which must be an hour boundary `YYYY-MM-DDTHH:00:00Z`; always
passes `--way-back "$HOME/.tr-settle-weight/way_back.txt"` at every weight,
weight `0` included, passes `--ramp "$(cat "$HOME/.tr-settle-weight/ramp.txt")"`
at every positive weight (omit `ramp.txt` and `--ramp` on a weight-zero pool
read while keeping `--way-back "$HOME/.tr-settle-weight/way_back.txt"`),
and passes `--previous-end` from `$HOME/.tr-settle-weight/last_pool_end.txt`
and `--handoff` from `$HOME/.tr-settle-weight/handoff.txt` on every apply pool
read of a weight following a closing read; omit `prev_end`, `handoff`,
`--previous-end`, and `--handoff` on the first step's pool and on weight `1`'s
pool after weight `0`, and on a fresh pool after a prescribed restart at
weights `5`, `50`, and `100` omit `prev_end` and `--previous-end` while keeping
`--handoff` alongside `--start S`,
`--restart-journal "$HOME/.tr-settle-weight/restart_journal.json"`, and
`--release COMMIT` (read from `fastpath_release` in `infra/fastpath.tf` on the
commit that pinned the release the roll took) in place of `--applied`):

```bash
(
  applied="${APPLIED:-2026-12-22T11:20:00Z,2026-12-22T11:20:30Z}"
  weight_val="$(cat "$HOME/.tr-settle-weight/configured_weight.txt")" || exit 1
  pool_end="$(cat "$HOME/.tr-settle-weight/last_hour_end.txt")" || exit 1
  prev_end="$(cat "$HOME/.tr-settle-weight/last_pool_end.txt")" || exit 1
  handoff="$(cat "$HOME/.tr-settle-weight/handoff.txt")" || exit 1
  test -f "$HOME/.tr-settle-weight/ramp.txt" && test -r "$HOME/.tr-settle-weight/ramp.txt" || exit 1
  read -r -a hours_arr <<< "${HOURS:-2026-12-22T11:00:00Z 2026-12-22T12:00:00Z}"
  [ "${#hours_arr[@]}" -gt 0 ] || exit 1
  edge_args=()
  other_args=()
  for h in "${hours_arr[@]}"; do
    tag="${h//:/}"
    edge_args+=("${h}=$HOME/.tr-settle-weight/edge_lb_${tag}.json")
    other_args+=("${h}=$HOME/.tr-settle-weight/other_lb_${tag}.json")
  done
  python3 scripts/fastpath/settle_weight_gate.py \
    --weight "${WEIGHT:-50}" --configured-weight "$weight_val" \
    --applied "$applied" \
    --end "$pool_end" \
    --previous-end "$prev_end" \
    --handoff "$handoff" \
    --ramp "$(cat "$HOME/.tr-settle-weight/ramp.txt")" \
    --way-back "$HOME/.tr-settle-weight/way_back.txt" \
    --scope pool --nodes "${NODES:-tr-fastpath-23,tr-fastpath-24}" \
    --edge-lb "${edge_args[@]}" \
    --other-lb "${other_args[@]}" \
    --journal "${JOURNAL_OUT:-$HOME/.tr-settle-weight/journal.json}" || exit $?
) || exit $?
```

The script prints one JSON object naming every gate's state (`met`, `not_met`,
`missed`, `stop`, or `skipped`) and the numbers behind it, and exits `0` when
every gate read is met, `3` when any is not met before 72 hours on a
non-closing pool (or on hour scope) and none missed or stopped, `5` when still
not met on a positive-weight pool at 72 hours or on a closing pool read (held
for a person to decide, not a fail), `1` when any is missed and none stopped,
`4` on any stop, and `2` when the read fails. Every threshold, baseline rule,
and input check lives in `scripts/fastpath/settle_weight_gate.py`:

- Configured weight (read at apply and at every read): `trusted-router-control-map`
  must map every gateway host in `hostRules` to
  `trusted-router-service-surfaces` and configure that matcher's settle route
  weighted backends to the exact global backend services
  `projects/quill-cloud-proxy/global/backendServices/tr-fastpath-edge-backend`
  and
  `projects/quill-cloud-proxy/global/backendServices/trusted-router-control-terminal-c1-backend`
  at the step's weight, read from
  `$HOME/.tr-settle-weight/configured_weight.txt` and passed via
  `--configured-weight N`. Any read whose configured weight differs from
  `--weight` is refused (exit `2`), except a closing pool read
  (`--scope pool --closing` on weight `1`, `5`, or `50`), where
  `--configured-weight` must equal the next weight now held (`5`, `50`, or
  `100`) and any other value is refused. No measured traffic share gate is used.
- `hard` (`stop`, read every hour): edge answer statuses come whole from the
  edge's `fastpath edge settle pass total:` `status` counts (per process, on
  the wide bounds): no status below 400 other than 200 or 202, and no 5xx
  other than 503. Load balancer request logs (`edge_lb` and `other_lb`) are
  read only for entries the backend did not send (`statusDetails` other than
  `response_sent_by_backend`) and entries at `WARNING` or above, which no
  exclusion in `infra/logging_sampling.tf` samples; backend-sent entries below
  `WARNING` are ignored there. Among those unsampled load balancer entries: no
  untimed or odd answers on either backend, no edge throttle or
  non-backend-sent-503 failure, no edge entry whose `statusDetails` is neither
  `response_sent_by_backend` nor beginning `client_disconnected_`, no edge
  unanswered entry other than a caller disconnect, and no direct balancer
  failure or unexpected unanswered call. Also no rise in wide `cut` (a pass
  the edge broke off, or ended with no status from Python, while its caller
  was still there). Pass-total lines mixing entries with and without `cut`
  fail the read; when no line carries `cut` (before the `#3820` timing
  release), `hard` reads `not_met`. No gate reads sampled entries or estimates
  a rate from samples.
- `comparison` (`stop`, read every hour via `--compare`, and also checked
  against `--journal`): no `fastpath.settle_differs` line in the span on any
  node in either `--journal` or `--compare`, and no active process's `differs`
  in its `fastpath edge settles total:` lines grew in either read from its
  last line strictly before the span's start (`at_ms < S`, zero for a process
  started after) to its closing line (its first line at or after
  `E + 5 minutes` or its `last=1` line in `--compare` and in `--journal` on a
  closing read without `--compare`, or its latest line in `--journal`
  otherwise). If `--journal` and `--compare` carry a line for the same
  process at the same `at_ms` with different totals, the read is refused. A
  process with neither closing line in `--compare`, or in `--journal` on a
  closing read without `--compare`, fails the read (read again
  later), and any file at 100,000 entries is refused. Every restart within a
  pool, planned or not, starts the step again (on a `--scope pool` read,
  closing reads included, any process of a node in `--nodes` whose `started_ms`
  or systemd start line is within the read's span, at or after the read's start
  `S` and before the read's end (`B1 + 5 minutes` on a closing read, `E`
  otherwise), refuses the read with exit `2`, while a process started at or after the read's end, in
  the read's tail, does not refuse it; the coverage rules are unchanged, so an
  old process that stopped before the end still leaves a gap that refuses the
  read). When a restart within a closing read's span refuses it, take the way
  back (step 6) and ramp again from weight `1`, since without that closing
  read's handoff no later weight can be read. A process that stopped within the
  step without a `last=1` line leaves differences that cannot be read: once why
  it stopped is known, the step starts again at the first hour boundary at
  least five minutes after the systemd start line that replaced the stopped
  process, the same rule as the timing release's, so the stopped process's
  lines fall before the read's five-minute lookback, its hours, count and
  baselines included. A closing read that can never complete, because a process
  ended in the closing tail without a `last=1` line before writing the
  comparison close at or after `E + 5 minutes`, is recovered as a restart
  within its span is: once why it stopped is known, take the way back (step 6)
  and ramp again from weight `1`. When a restart falls before the bound a `--start` pool
  requires (`R1 + 5 minutes` at weight `1`; the handoff's `B1 + 5 minutes` at
  weights `5`, `50`, and `100`), restart that node once more by "Taking a
  pinned release"'s leave and restart (the other node serving, the balancer
  saying `HEALTHY` of it before and after) at or after the bound, then read the
  fresh `--start` pool at the first hour boundary at least five minutes after
  that start, as for any prescribed restart. When a node is replaced or added
  under a new name during a step, once the old node has drained and is removed,
  restart a serving node once more by "Taking a pinned release"'s leave and
  restart (the other node serving, the balancer saying `HEALTHY` of it before
  and after) only once the retired node has written its last line, then read
  the fresh `--start` pool at the first hour boundary at least five minutes
  after that start, with `--nodes` naming only the nodes that serve, as for
  any prescribed restart. That prescribed restart starts
  both continuity chains afresh: read the fresh pool (`--start` at that hour
  boundary) without `--previous-end`, and read its first hourly read likewise
  without `--previous-end` and with the pool's `--restart-journal`. Pass
  `--restart-journal
  "$HOME/.tr-settle-weight/restart_journal.json"` and `--release COMMIT` (the
  40-hex release the roll took, read from `fastpath_release` in
  `infra/fastpath.tf` on the commit that pinned it) on every `--start` pool
  read so the script verifies the restart, and at weights `5`, `50`, and `100`
  (closing reads included) also pass `--handoff` from
  `$HOME/.tr-settle-weight/handoff.txt` (omitted and refused at weights `0` and
  `1`, since weight `0` sends the edge no settles) so the restart line is
  verified to fall at or after `B1 + 5 minutes` when the weight was surely
  held.
- `added` (pool scope only): met when the conservative bound holds (wide
  over-counts within `floor(narrow_passes/10)` over 25 ms,
  `floor(narrow_passes/100)` over 100 ms, `floor(narrow_passes/500)` over
  250 ms, and `1` over 1 s, with `narrow_passes > 0`); before `count` is met
  (`narrow_passes < min_passes`), the proportional parts (over 25 ms, 100 ms,
  and 250 ms) are never `missed` (only `met` or `not_met`), while the absolute
  cap (`narrow_over_1s > 1`, more than one pass over 1 s) still misses at once
  at any count; once `count` is met, `added` is missed when the opposite bound
  fails against the pool's own passes (narrow over-counts above
  `floor(wide_passes/10)` over 25 ms, `floor(wide_passes/100)` over 100 ms,
  `floor(wide_passes/500)` over 250 ms, or `1` over 1 s); `not_met` between.
- `count` (pool scope only): edge narrow completed `passes` from the settle
  pass totals (not `arrived`) reach the step's minimum (`100` at `1`, `500` at
  `5`, `1,000` at `50` and `100`).
- Coverage and windows: `--edge-lb` and `--other-lb` must give contiguous
  hourly `HOUR=FILE` entries (with every `HOUR` written as
  `YYYY-MM-DDTHH:00:00Z`) covering the whole overage span `[S, E)` (exactly
  one hour for `--scope hour`, a whole number of hours for `--start`/`--end`
  pools, and every hour touching `[A0, E)` or `[A0, B1 + 5 minutes)` for
  apply-bounded pools, with `S` the earliest time read and `E` the overage
  end), with each file recording its queried `backend`
  (`tr-fastpath-edge-backend` for `--edge-lb`,
  `trusted-router-control-terminal-c1-backend` for `--other-lb`), exact
  `[H - 30 s, H + 1 h)` query interval, and `fetched` time (at least five
  minutes after the earlier of the file's end and the read's end, and not later
  than the script's own UTC clock) beside
  `entries` (empty files included)
  and each entry selected into the hour holding its completion time (start plus
  latency, or start when untimed) and kept when its completion time lies in
  `[S, E)`. On `--scope hour`, `--previous-end` must equal `--start` (omitted
  only on the first hour of the first step, on the first hour after a way back,
  and on the first hour after a prescribed restart). On `--scope pool`, `--previous-end` and `--handoff` are
  both required when `--applied` is given at weights `5`, `50`, and `100`
  (closing reads included) and both refused on weight `1`'s apply pool after
  weight `0`: `--previous-end` must equal the narrow start
  (`A1 + 5 minutes`, matching the previous step's closing read end
  `B1 + 5 minutes`), and `--handoff WEIGHT,B0,B1` (recorded from the previous
  closing report's `next_weight` and `next_applied`) must match `--weight` and
  `--applied` exactly. A `--scope pool` read given `--start S` at any weight
  (closing reads included) refuses `--previous-end` and must pass
  `--restart-journal FILE` and `--release COMMIT` (a full 40-hex commit, the
  release the roll took, read from `fastpath_release` in `infra/fastpath.tf` on
  the commit that pinned it; required on every `--start` pool read, closing
  reads included, and refused elsewhere; malformed exits `2`). The restart
  journal holds systemd `Started fastpath.service` lines for nodes in `--nodes`
  (each carrying a unique 32-hex `INVOCATION_ID`, `UNIT` `fastpath.service`,
  and `SYSLOG_IDENTIFIER` `systemd`), with at least one naming `--release`
  (`Started fastpath.service - TrustedRouter fast admission node (COMMIT).`) in
  `(S - 65 minutes, S - 5 minutes]`; entries outside that interval are ignored
  for qualification, and `--restart-journal` is refused without `--start`,
  but for the first `--scope hour` read after a prescribed restart. On any `--start S` pool read (closing reads included),
  `--journal` must also hold no systemd `Started fastpath.service` line for a
  node in `--nodes` at a time `T` with `S - 5 minutes < T < S` (a start at
  exactly `S - 5 minutes` is allowed). On any read, a node not in `--nodes`
  whose last line is before `S - 5 minutes` does not refuse the read, while one
  with a line at or after `S - 5 minutes` refuses it. On any non-closing `--scope pool` read, `--end` must be an
  hour boundary written as `YYYY-MM-DDTHH:00:00Z` (refused otherwise, exit
  `2`), and the pool command reads it from
  `$HOME/.tr-settle-weight/last_hour_end.txt`. At weights `5`, `50`, and `100`, a `--start` pool read
  (closing reads included) must also pass `--handoff WEIGHT,B0,B1` (its
  `WEIGHT` must equal `--weight`), and the qualifying restart line must be at
  or after `B1 + 5 minutes` (when the weight was surely held) so passes from an
  earlier weight cannot count toward the pool; at weights `0` and `1`,
  `--handoff` is refused with `--start` (weight `0` sends the edge no settles,
  so no earlier pass can count toward weight `1`). Every positive-weight
  `--scope pool` read (closing reads included) must also pass
  `--ramp "$(cat "$HOME/.tr-settle-weight/ramp.txt")"` (`R0,R1`, weight `1`'s
  apply start and completion after weight `0`, written to
  `$HOME/.tr-settle-weight/ramp.txt` when weight `1` is applied; refused when
  missing or malformed, on `--scope hour`, or at weight `0`) so evidence from
  before a way back cannot count toward a later ramp: at weight `1` with
  `--applied A0,A1`, `A0,A1` must equal `R0,R1` exactly; at weights `5`, `50`,
  and `100` with `--applied A0,A1`, `A0` must be at or after `R1`; on any read
  that takes `--handoff WEIGHT,B0,B1`, `B0` must be at or after `R1`; on any
  closing read with `--next-applied B0,B1`, `B0` must be at or after `R1`; and
  with `--start S` at any positive weight, the qualifying restart line must
  also be at or after `R1 + 5 minutes` (when weight `1` surely held in this
  ramp). Every `--scope pool` read (weight `0` and closing reads included) and
  every `--scope hour` read at every weight must also pass
  `--way-back "$HOME/.tr-settle-weight/way_back.txt"` (refused when missing):
  if `$HOME/.tr-settle-weight/way_back.txt` does not exist no way back has been
  taken, and when it exists the script reads its UTC confirmation time `W0`
  (unreadable or malformed exits `2`) and refuses (exit `2`) any pool read when
  `--start` (or `A0`) is before `W0` (and at positive weights when `R0` is not
  after `W0`), and any hour read when `--start` is before `W0`.
  So `hard` and `comparison` cover every hour without a gap through every apply
  and weight change, and every pass at a positive weight is covered from its
  apply. Wide baselines use the last line strictly before the overage start
  (`at_ms < S`), wide closes use the first line at or after the overage end
  (`at_ms >= E`), narrow baselines use the first line at or after the narrow
  start (`at_ms >= A1 + 5 minutes`, or `>= S`), and narrow closes use the last
  line strictly before the narrow end (`at_ms < B0` on a closing read, or `< E`
  otherwise). Journal lookbacks are taken from the earliest time read
  (`S - 5 minutes` through `E + 3 minutes`, or through `E + 7 minutes` for
  `--journal` on a closing read without `--compare`; `S - 5 minutes` through
  `E + 7 minutes` for `--compare`). Every node in `--nodes` must cover `[S, E)`
  in the journal. Each process line carries a 32-hex `_SYSTEMD_INVOCATION_ID`
  and each systemd `Started fastpath.service` line carries a 32-hex
  `INVOCATION_ID`; missing or malformed ids, two processes sharing an id, or
  two starts sharing an id refuse the read. A process matches its systemd start
  by that id alone, writes its all-zero `last=0` start line within 5 s of
  `started_ms`, and on a `--start` pool read runs the release its own start
  line names. A process started at or after `S - 5 minutes` whose start is not
  in the reads refuses a `--start` pool read; without `--restart-journal`
  (`--scope hour` or `--applied` pool), a leading process starting before `S`
  with no earlier process or systemd start on its node may have its start
  before `S - 5 minutes`. A single trailing systemd start at or after `E` after
  every other start on its node need not yet have a process in the read; every
  other systemd start in `--journal` must match a process. A process replaced
  on its node before `S - 5 minutes` is left out before its shutdown lines are
  checked. A process without its start line or without a clean stop (`last=1`)
  that is not still running fails the read; on `--scope pool`
  (closing reads included), any process of a node in `--nodes` whose
  `started_ms` or systemd start line is within the read's span, at or after the
  read's start `S` (`A0` on an apply pool, `--start` on a restarted pool) and before the read's
  end (`B1 + 5 minutes` on a closing read, `E` otherwise), refuses the read
  (exit `2`), while a process started at or after the read's end, in the read's
  tail, does not refuse it (the coverage rules are unchanged: an old process
  that stopped before the end still leaves a gap that refuses the read), so
  every restart within a pool, planned or not, starts the step again (and when
  a restart within a closing read's span refuses it, take the way back in step
  6 and ramp again from weight `1`, since without that closing read's handoff
  no later weight can be read); on
  `--scope hour`, a restart gap after a clean stop (`last=1`) may be at most
  60 seconds, including a clean stop before `E` followed by a verified start
  (systemd start line and pass start line) after `E` within 60 seconds; the process
  sets of settles totals and pass totals are compared over each process's
  whole life within the read (start to `last=1`), so a clean stop whose two
  final lines straddle `S` or `E` is one process in both; and a process's
  `last=1` settles total must have `at_ms` at or before its `last=1` settle
  pass total's (`fastpath/internal/service/service.go` finishes `WaitSettles`
  before `FlushPasses`).
- Alerts and health: before applying a step and at every read, every node in
  `tr-fastpath-edge-backend` is `HEALTHY`, and no incident is open or opened
  during the span for any policy whose name begins `TR Fast path`, plus
  `TR Gateway: settle unavailable surge`,
  `TR Gateway: billing path 5xx`, and
  `TR Gateway: settle 503 not marked retryable`.
- Holding and failing: each hour, `hard` and `comparison` are read without a
  gap from the first step's start through weight `100` (the hour that holds an
  apply included), and either failing (`stop`, exit `4`) stops the step at
  once until why is known. The pool, from the step's apply (or fresh start
  after a prescribed restart) to the latest hour's end, is read every hour: the
  step is met when every hour's `hard` and `comparison` is met, `added` is met,
  and `count` reaches its minimum; it fails at once when a pool gate is missed
  (exit `1`); and when `count` or `added` is still not met `72` hours after the
  step's start, it exits `5` and stays held at its weight for a person to
  decide rather than failing. A closing pool read has a fixed end, so if it is
  neither met nor missed it exits `5` at once, held for a person to decide.
  Any pool read whose wide span goes past `72` hours after the step's start
  first judges the pool at that `72`-hour hold point, exiting `1` if missed or
  `5` if undecided there and judging the whole span only if it was met there.
  No rate gate or hourly statistical gate remains.
- Step start and timing release: whatever weight is held when the timing
  release reaches the last node of `tr-fastpath-edge-backend` restarts its
  measurement (hours, pool, count, and 72-hour hold) at the first hour
  boundary at least five minutes after the last systemd start that came with
  the release, so the old binary's start lines fall before the read's
  five-minute lookback. That prescribed restart starts both continuity chains
  afresh: read the fresh pool (`--start` at that hour boundary) without
  `--previous-end`, and read its first hourly read likewise without
  `--previous-end` and with the pool's `--restart-journal`. Pass
  `--restart-journal
  "$HOME/.tr-settle-weight/restart_journal.json"` and `--release COMMIT` (the
  40-hex release the roll took, read from `fastpath_release` in
  `infra/fastpath.tf` on the commit that pinned it) on every `--start` pool
  read so the script verifies the restart, and at weights `5`, `50`, and `100`
  (closing reads included) also pass `--handoff` from
  `$HOME/.tr-settle-weight/handoff.txt` (omitted and refused at weights `0` and
  `1`, since weight `0` sends the edge no settles) so the restart line is
  verified to fall at or after `B1 + 5 minutes` when the weight was surely
  held. Otherwise, each positive weight's pool is read by its own
  apply times (`--applied A0,A1`, not an hour boundary), with overages from
  `A0` to `E` (or to `B1 + 5 minutes` on a closing read) and minimum count and
  proportional allowances from `A1 + 5 minutes` to `E` (or to `B0` on a closing
  read), so the five-minute propagation margin after an apply counts in both
  pools' overages and in neither pool's count, and a first positive weight
  after weight `0` is covered from its own apply. When raising from a positive
  weight (`1`, `5`, or `50`), read the step before it once more as a closing
  pool read (`--scope pool --closing --next-applied B0,B1`, with `--weight` set
  to the step it closes and `--configured-weight` at the next weight now held),
  where its `added` must still be met (its `count` already is), a miss is a
  failed read of the step it closes with the same way back from the weight now
  held as any missed pool read (section 6), and an undecided closing read exits
  `5` at once for a person to decide; passing that closing read's end
  (`B1 + 5 minutes`) as `--previous-end` and its `next_weight` and
  `next_applied` (`next_weight,B0,B1`) as `--handoff` chains the next step's
  pool while hourly `hard` and `comparison` reads continue without a gap across
  the handoff.

The comparison's counted day is a day at `100`, since a settle that does not
pass the edge is not compared. It is read no sooner than a quarter of an hour
after its end, from three things, with the day's own times in place of these. A
nonzero exit of any read below is a failed read and must not be treated as whole.

What the nodes said, us-central1's alone, as in the gate's reads above, from
twelve minutes before the day to twelve after it, since
a difference within ten minutes of either end is of the day and a node writes its
totals once a minute: each node's totals since its process started (`fastpath edge
settles total:`), the line of each end of its routing snapshot, and
the line of each settle that was counted apart or that differs, each with its
node's name first and its log timestamp second:

```bash
(set -o pipefail; gcloud logging read 'logName="projects/quill-cloud-proxy/logs/fastpath_journal"
  AND resource.labels.zone:"us-central1-"
  AND labels."unit"="fastpath.service"
  AND (jsonPayload.MESSAGE:"metric=edge_settles" OR jsonPayload.MESSAGE=~"(^| )fastpath[.]settle_apart " OR jsonPayload.MESSAGE=~"^fastpath[.]settle_differs " OR jsonPayload.MESSAGE:"fastpath edge snapshot: expired ")
  AND timestamp>="2026-12-22T23:48:00Z" AND timestamp<"2026-12-24T00:12:00Z"' \
  --project=quill-cloud-proxy --limit=1000000 \
  --format='value(labels."compute.googleapis.com/resource_name",timestamp,jsonPayload.MESSAGE)' > settles.log) || exit 1
```

What each of their processes passed, over the same times. One that ended before
its first totals is in none of the lines above, but wrote the first of these
before it served anything:

```bash
(set -o pipefail; gcloud logging read 'logName="projects/quill-cloud-proxy/logs/fastpath_journal"
  AND resource.labels.zone:"us-central1-"
  AND labels."unit"="fastpath.service"
  AND jsonPayload.MESSAGE:"fastpath edge settle pass total: "
  AND timestamp>="2026-12-22T23:48:00Z" AND timestamp<"2026-12-24T00:12:00Z"' \
  --project=quill-cloud-proxy --limit=1000000 --format='value(jsonPayload.MESSAGE)' > passes.log) || exit 1
```

And which node served a settle within the day, and when, by the balancer's log
and by nothing that a node says of itself. That log has the address that a
request went to. Which node had it is in the network's flow log, a node that is
gone too: the second command asks for the first flow and the last that it has to
the address, from an hour before the day to an hour after it. A name is not used
twice, so where the two have one name, no other node had the address between
them, and the third command takes no request from outside that time:

```bash
(set -o pipefail; gcloud logging read 'resource.type="http_load_balancer"
  AND resource.labels.backend_service_name="tr-fastpath-edge-backend"
  AND httpRequest.requestUrl=~"^https?://[^/?#]+/internal/gateway/settle([?].*)?$"
  AND httpRequest.serverIp:*
  AND timestamp>="2026-12-23T00:00:00Z" AND timestamp<"2026-12-24T00:00:00Z"' \
  --project=quill-cloud-proxy --limit=1000000 --format='value(httpRequest.serverIp,timestamp)' > served_raw.txt) || exit 1
(set -o pipefail; for ip in $(cut -f1 served_raw.txt | sort -u); do for order in asc desc; do
    gcloud logging read 'logName="projects/quill-cloud-proxy/logs/compute.googleapis.com%2Fvpc_flows"
      AND jsonPayload.connection.dest_ip="'"$ip"'" AND jsonPayload.dest_instance.vm_name:*
      AND timestamp>="2026-12-22T23:00:00Z" AND timestamp<"2026-12-24T01:00:00Z"' \
      --project=quill-cloud-proxy --order="$order" --limit=1 \
      --format='value(jsonPayload.connection.dest_ip,jsonPayload.dest_instance.vm_name,jsonPayload.start_time,jsonPayload.end_time)' || exit 1
  done; done > nodes.txt) || exit 1
(set -o pipefail; awk -F'\t' '
    function time(t) { sub(/Z$/, "", t); return substr((t ~ /[.]/ ? t : t ".") "000000000", 1, 29) }
    FILENAME == ARGV[1] {
      if (($1 in node) && node[$1] != $2) { print $1 " was of " node[$1] " and of " $2 > "/dev/stderr"; bad = 1 }
      if ($3 == "" || $4 == "") { print "a flow to " $1 " has no start or no end" > "/dev/stderr"; bad = 1 }
      node[$1] = $2; known++
      if (!($1 in from) || time($3) < from[$1]) from[$1] = time($3)
      if (time($4) > to[$1]) to[$1] = time($4)
      next }
    !($1 in node) { print "no node has " $1 ", which served at " $2 > "/dev/stderr"; bad = 1; next }
    { at = time($2) }
    at < from[$1] || at > to[$1] { print "the flow log has " $1 " from " from[$1] " to " to[$1] ", and it served at " at > "/dev/stderr"; bad = 1; next }
    { print node[$1], $2 }
    END { if (!known) { print "no node was read" > "/dev/stderr"; exit 1 } exit bad }' nodes.txt served_raw.txt > served.txt) || exit 1
```

The first read keeps a tenth of the quick successes, as the gates above say,
so `served.txt` is a sample of the day's settles and not all of them. An
address that no node has ends the command with an error, and so do a list with
no node, an address that was of two, and a request from before the first flow to
its address or after the last. The flow log is written late, often by a quarter
of an hour, so where it has no flow yet, or none so late, the second and the
third of those commands are run again after that time. A day in which an address was of two
nodes is not read by this text, and the gate takes a later one. The nodes' lines
and the balancer's are whole only if their commands exited 0 and each read ended
under its limit:

```bash
log=$(wc -l < settles.log) && passed=$(wc -l < passes.log) && sample=$(wc -l < served.txt) \
  && test "$log" -lt 1000000 && test "$passed" -lt 1000000 && test "$sample" -lt 1000000 && echo whole
```

One that is not is read again in parts of the day, and the parts put together.
Then run `comparison_day.py`, passing `--earlier N` for each earlier counted
day's `compared` count (repeatable, up to seven; omit `--earlier` only on the
first counted day when no earlier counted day exists):

```bash
python3 scripts/fastpath/comparison_day.py --of settle --start 2026-12-23T00:00:00Z \
  --served served.txt --passes passes.log --apart apart.txt --earlier 2000 --earlier 2400 settles.log
```

It exits 0 only if every settle that arrived has its end, none differs (from
ten minutes before the day to ten minutes after it), failed, answered, asked,
or hit `passed.no_rules`, every node that served within the day reported
within ten minutes of serving, and `compared` is at least `least` (the larger
of 1,000 and half the mean of the `--earlier` days). It names a process whose
totals stop without `last=1`: see in the node's journal what ended it, and if
that was no settle's doing, say so with `--explained PROCESS`.

From step 11's gate on, a window of the standing comparison is read in place of
a day (section 8.1 of the design): four hours in a row or more at weight `100`,
that begin once every node and router that can serve has the code compared and
the cause of the last difference is mended there. The reads are the same, with
the window's start and end in place of the day's, and `comparison_day.py` gets
its end as `--end` and no `--earlier`, so `least` is 1,000. A release that
changes nothing on the path compared, or a node replaced, does not begin it
again.

Each settle that was counted apart must have its line too, and `apart.txt` has
the authorization of each. One failure is let through: `failed.no_snapshot`
within a minute of the end of its own node's routing snapshot, which the node
tells of (`fastpath edge snapshot: expired`). A snapshot ends when a price or a
retirement in it takes effect, the router compiles the next one only then, and
for those seconds the edge has none and leaves each settle to Python, as it
should. What the tool prints as `between_snapshots` is how many there were. Any
other is of a node that gets no snapshot: read its `fastpath edge snapshot:`
lines.

Go on to step 11 (`TR_FASTPATH_EDGE_SETTLE_WORKSPACES` and
`TR_FASTPATH_EDGE_SETTLE_PERCENT` in `scripts/deploy/rollout.sh`; "Answering
settles", below) only once:

- it has exited 0 for the window, or for a day. It holds the edge to every settle that the
  comparison takes (the edge's `arrived`). Any other settle is answered by
  Python, before step 11 and after it, so the winners in the lease's books are
  not held against the edge's counts
  (`docs/design/fast-admission-terminals.md`, section 8, step 10);
- every node ran, for the whole of that time, a release that says a differing
  record's members in a line of their own (`fastpath.settle_record_members`).
  One from before that, as a9ddb48ee is, writes the difference only after it has
  looked for the other record, so one that stops meanwhile can leave no trace of
  it;
- `tr_lease_quarantine`, read whole as step 7 of "Stopping, and going back"
  reads it, has no entry but those whose cause is mended and written down. No
  comparison and no audit sees that a key's usage went unbooked
  (`usage_unbooked`), and its alert closes by itself.

### 6. The way back

To stop routing settles through the edge at any point:

1. If step 11 has already enabled Go settle answers, clear
   `TR_FASTPATH_EDGE_SETTLE_WORKSPACES` and set
   `TR_FASTPATH_EDGE_SETTLE_PERCENT=0` in `scripts/deploy/rollout.sh` and in
   `tests/test_fastpath_lists.py`, both in one change, with whatever else "To stop"
   in "Answering settles" has in it, and deploy through
   `.github/workflows/deploy-production.yml`. If its billing gate
   (`scripts/deploy/assert_no_billing_5xx.sh`) rolls it back for a 5xx of the
   edge's own, do 2 to 4 first and then this: at weight `0` no new settle reaches
   the edge, and one that it had won is won for Python's retry too.
2. Set `fastpath_edge_settle_weight = 0` in `infra/fastpath_edge_backend.tf`,
   merge, and let `.github/workflows/infra-apply.yml` apply (`0 to add, 1 to
   change, 0 to destroy` on `google_compute_url_map.control`; from 100 it is `3
   to change`, the other two being the policies **TR Fast path: no settle
   compared** and **TR Fast path: settles answered and none compared**, which
   it switches off). Because
   `trusted-router-control-terminal-c1-backend` remains in the weighted rule
   at weight `0` even when the edge is at `100`, setting
   `fastpath_edge_settle_weight = 0` sends 100% of `/internal/gateway/settle`
   straight back to `trusted-router-control-terminal-c1-backend` at once
   without shifting any URL map rule index.
3. Read back `gcloud compute url-maps describe trusted-router-control-map --global --project=quill-cloud-proxy --format=json`
   to confirm weight `100` on `trusted-router-control-terminal-c1-backend`
   and `0` on `tr-fastpath-edge-backend`, and verify `/internal/gateway/settle`
   traffic on `tr-fastpath-edge-backend` drops to zero.
4. Once the url-map read-back confirms weight `0`, write that UTC confirmation
   time (`W0`) atomically to `$HOME/.tr-settle-weight/way_back.txt`, remove the
   ramp, handoff, configured-weight, and checkpoint files (`ramp.txt`,
   `handoff.txt`, `configured_weight.txt`, `last_hour_end.txt`, and
   `last_pool_end.txt`) from `$HOME/.tr-settle-weight`, and unset `RAMP` so a
   later ramp cannot read or reuse an earlier ramp, handoff, weight, or hour:

   ```bash
   mkdir -p "$HOME/.tr-settle-weight" && python3 - "$HOME/.tr-settle-weight/way_back.txt" <<'PY' && rm -f "$HOME/.tr-settle-weight/ramp.txt" "$HOME/.tr-settle-weight/handoff.txt" "$HOME/.tr-settle-weight/configured_weight.txt" "$HOME/.tr-settle-weight/last_hour_end.txt" "$HOME/.tr-settle-weight/last_pool_end.txt" && unset RAMP
   import datetime as d, os, sys
   out_path = sys.argv[1]
   tmp = out_path + ".tmp"
   with open(tmp, "w", encoding="utf-8") as handle:
       handle.write(d.datetime.now(d.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") + "\n")
   os.replace(tmp, out_path)
   PY
   ```

That is all that is done in a hurry, and it leaves two things as they were:

- **The policy still has `fastpath_edge_settles`, which a release from before
  step 1 refuses.** Such a node keeps the policy that it holds and, once that
  has expired, passes every request to Python. So before any node is given
  such a release: set `TR_FASTPATH_EDGE_SETTLES=false` in
  `scripts/deploy/rollout.sh` and deploy every region; confirm every region
  serves 100% traffic on the new revision and wait until no instance of any
  earlier revision remains (also compare the revision check in
  "Backfilling `lease_id` and running the lease census", "1. The old-writer wait"):

  ```bash
  (
    umask 077
    work="$(mktemp -d)" || exit 1
    trap 'rm -rf "$work"' EXIT
    : > "$work/traffic.txt"
    for region in us-central1 us-east4 europe-west4 southamerica-east1; do
      (set -o pipefail; gcloud run services describe trusted-router --region="$region" --project=quill-cloud-proxy --format='value(status.traffic)' > "$work/traffic-${region}.txt") || exit 1
      test -s "$work/traffic-${region}.txt" || exit 1
      awk -v r="$region" '{print r, $0}' "$work/traffic-${region}.txt" >> "$work/traffic.txt" || exit 1
    done
    (set -o pipefail; gcloud auth print-access-token > "$work/token.txt") || exit 1
    test -s "$work/token.txt" || exit 1
    token="$(tr -d '\r\n' < "$work/token.txt")" || exit 1
    test -n "$token" || exit 1
    start_time="$(python3 -c 'import datetime as d; print((d.datetime.now(d.timezone.utc) - d.timedelta(minutes=15)).strftime("%Y-%m-%dT%H:%M:%SZ"))')" || exit 1
    end_time="$(python3 -c 'import datetime as d; print(d.datetime.now(d.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))')" || exit 1
    : > "$work/instance_pages.jsonl"
    page_token=""
    while :; do
      page_args=()
      if [ -n "$page_token" ]; then
        page_args=(--data-urlencode "pageToken=${page_token}")
      fi
      (set -o pipefail; curl -fsS -G -H "Authorization: Bearer ${token}" \
        https://monitoring.googleapis.com/v3/projects/quill-cloud-proxy/timeSeries \
        --data-urlencode 'filter=resource.type="cloud_run_revision" AND resource.labels.service_name="trusted-router" AND metric.type="run.googleapis.com/container/instance_count"' \
        --data-urlencode "interval.startTime=${start_time}" \
        --data-urlencode "interval.endTime=${end_time}" \
        --data-urlencode 'aggregation.alignmentPeriod=60s' \
        --data-urlencode 'aggregation.perSeriesAligner=ALIGN_MAX' \
        --data-urlencode 'aggregation.crossSeriesReducer=REDUCE_SUM' \
        --data-urlencode 'aggregation.groupByFields=resource.labels.location' \
        --data-urlencode 'aggregation.groupByFields=resource.labels.revision_name' \
        ${page_args[@]+"${page_args[@]}"} > "$work/page.json") || exit 1
      (set -o pipefail; jq -se 'length == 1 and (.[0] | type == "object") and (.[0] | ((has("executionErrors") | not) or .executionErrors == []) and ((has("unreachable") | not) or .unreachable == []) and ((has("nextPageToken") | not) or (.nextPageToken | type == "string")) and ((has("timeSeries") | not) or (.timeSeries | type == "array")))' "$work/page.json" >/dev/null) || exit 1
      (set -o pipefail; jq -c '.' "$work/page.json" >> "$work/instance_pages.jsonl") || exit 1
      page_token="$(jq -r '.nextPageToken // empty' "$work/page.json")" || exit 1
      [ -n "$page_token" ] || break
    done
    cat "$work/traffic.txt"
    (set -o pipefail; jq -s '[.[].timeSeries[]? | {region: .resource.labels.location, revision: .resource.labels.revision_name, latest_instances: (.points[0].value.int64Value | tonumber)}]' "$work/instance_pages.jsonl") || exit 1
  ) || exit 1
  ```

  A nonzero exit is a failed read. Each Monitoring page must exit 0 and carry
  one JSON object whose `executionErrors` and `unreachable`, where there,
  are empty lists, whose `timeSeries`, where there, is a list, and whose
  `nextPageToken`, where there, is a string (an empty body, any other JSON
  value, a partial answer, or any of those fields of another kind fails the
  read before any page is added). The
  Monitoring read follows `nextPageToken` across every
  page until none remains so no earlier revision on a later page is missed. Proceed only once `latest_instances` is `0`
  (or no series remains) for every revision from before the
  `TR_FASTPATH_EDGE_SETTLES=false` deploy across all four regions, and every
  node's journal has
  `fastpath edge policy: poll status=200 outcome=installed` with an
  `issued_at` later than the end of the last region's deploy. A later step may have
  written rows that such a release cannot read, and then it is not pinned at all:
  the floors are in 6 of "Stopping heartbeat marks, and going back" and in "The
  releases do not go back" of "Requests that do not stream", which may ask for a stop
  of its own first. Only then, and above every floor, pin
  the older release ("Pinning a release"). The first node that takes it must
  then log `outcome=installed` or `outcome=unchanged`; `outcome=refused`
  means that the member is still published: stop there, with the other node
  serving on the release it has.
- **The route keeps its 24 s at weight 0**, for the settles that go straight
  to Python too. The limit is the weighted rule's, so it goes only with the
  rule: a change of `infra/control_lb_url_map.tf` that puts
  `/internal/gateway/settle` back among the plain terminal paths, which the
  watchdog and the URL map script read as they do today's map. Removing the
  weighted settle rule in `infra/control_lb_url_map.tf` (and
  `fastpath_edge_settle_weight` in `infra/fastpath_edge_backend.tf`) must be
  accompanied in the same change by `on = false` for `settle` in
  `fastpath_compared` (`infra/fastpath_alerts.tf`), which reads the weight and
  keeps its entry, as the apply refuses to delete a policy, and in its tests
  (`tests/test_fastpath_standing_comparison.py`,
  `test_a_minute_in_which_one_was_compared_is_counted` and
  `test_answered_without_comparison_pages_per_region_while_the_route_carries_everything`,
  which sets that weight); and by reversing the route assertions that pin
  that weighted rule: `tests/test_control_lb_deadlines.py`
  (`test_settle_route_has_an_explicit_deadline_and_keeps_existing_rule_indices`,
  `test_each_weight_accepts_every_runbook_step_and_rejects_other_weights`),
  `tests/test_billing_settle_503.py`
  (`test_gate_default_grace_covers_settle_route_timeout_plus_ingestion_grace`),
  `tests/test_control_lb_url_map_parity.py`
  (`test_terminal_rule_parity_paths_backends_and_plain_service`), and
  `tests/test_deploy_watchdog.py`
  (`test_terminal_route_is_read_from_terraform_and_matches_the_url_map_and_probes`,
  `test_terraform_split_settle_route_is_conclusive_at_any_weight`,
  `test_terraform_unreadable_split_keeps_versioned_usable_and_marks_unversioned_unreadable`,
  `test_weight_replacement_works_from_any_configured_step`). Nothing calls
  for that while the alert and the gate read both backends.

## Raising the heartbeat route weight

`fastpath_edge_heartbeat_weight` (`infra/fastpath_edge_backend.tf`) is the
share, in percent, of the enclave's unversioned `/internal/gateway/heartbeat`
calls that the control load balancer sends through `tr-fastpath-edge-backend`.
The remainder stays on `trusted-router-control-terminal-c1-backend`, never on
the multi-region `trusted-router-control-backend`.
`/v1/internal/gateway/heartbeat`, `/v1/internal/gateway/settle`, and both
refunds stay on the plain `trusted-router-control-terminal-c1-backend` rule,
and `/internal/gateway/settle` keeps its own weighted rule. Both sides of the
split serve from `us-central1`, so raising this weight moves no heartbeat
across regions.

Follow step 13 of `docs/design/fast-admission-terminals.md` (section 5.2 and
section 8) in strict order. Do not raise `fastpath_edge_heartbeat_weight`
above `0` until steps 1 through 4 are complete.

The step comes as two changes, and the second is not merged before the first
has rolled out, since each rolls out by itself as soon as it is merged
(`deploy-production.yml` for the routers and the scripts, `infra-apply.yml`
for `infra/`, whatever else has or has not happened):

1. Everything but the route: Go (steps 1 and 3 below, already on every node),
   the router's policy field `TR_FASTPATH_EDGE_HEARTBEATS` (step 2, which
   needs step 12's second marks and publishes nothing until its setting is
   on), and what watches the route (step 4, up to "Before applying"): the
   comparison tool, the URL map script, the 5xx gate, the alert, and both
   backends' request logs kept in full for what fails. These read the map as
   it is today and as it will be. The watchdog has nothing to learn: no
   monitor calls the heartbeat path.
2. The route itself, at weight `0` (`infra/control_lb_url_map.tf` and
   `fastpath_edge_heartbeat_weight`; the rest of step 4). Merged only once
   the first change's deploy has ended in every region and its alert has been
   reconciled: the route's 24 s holds for every unversioned heartbeat from
   its apply on, also at weight `0`, and nothing before the first change
   pages or fails a deploy for a heartbeat that the balancer cut off there.

### 1. Go on every node

The switched-off half of step 13 is already merged and running on every
fast-path node: the Go edge accepts `fastpath_edge_heartbeats` in the signed
edge policy, checks and prices second-marked heartbeats beside Python
(`fastpath/internal/edge/heartbeat.go`, `heartbeat_compare.go`), and holds
`Stopping` (`fastpath/internal/service/service.go`) at 25 s past the 24 s
heartbeat route timeout.

Before moving on, confirm on every serving node that `/opt/fastpath/release`
names a release containing that code, the running process matches
`/opt/fastpath/fastpath`, and the balancer sees every node `HEALTHY`:

```bash
cat /opt/fastpath/release
sudo sha256sum /proc/$(systemctl show fastpath -p MainPID --value)/exe /opt/fastpath/fastpath
gcloud compute backend-services get-health tr-fastpath-edge-backend --global --project=quill-cloud-proxy
```

A node must also write both totals of its heartbeats, its passes' and its
comparison's, and name one process in them. A release from before the passes'
totals (91fa09273) writes the second alone, and one from before #3884
(a9ddb48ee) names two: the reads of step 5 refuse the lines of either. This
exits 0 only if each node that it prints has both and one process. A node that
the balancer named above and this does not print has neither. One whose process
started in these five minutes has two ids as well: wait, and read again:

```bash
(set -o pipefail; gcloud logging read 'logName="projects/quill-cloud-proxy/logs/fastpath_journal"
  AND labels."unit"="fastpath.service"
  AND (jsonPayload.MESSAGE:"fastpath edge heartbeat pass total: " OR jsonPayload.MESSAGE:"metric=edge_heartbeats ")' \
  --project=quill-cloud-proxy --freshness=5m --limit=1000 \
  --format='value(labels."compute.googleapis.com/resource_name",jsonPayload.MESSAGE)' |
  awk '!match($0, / process=[0-9a-f]+ /) { print $1, "a line names no process"; bad = 1; next }
    { id = substr($0, RSTART + 1, RLENGTH - 2); total[$1, / pass total: / ? "passes" : "comparison"] = 1 }
    !(($1, id) in seen) { seen[$1, id] = 1; ids[$1] = ids[$1] " " id; n[$1]++ }
    END { for (node in n) { ok = n[node] == 1 && ((node, "passes") in total) && ((node, "comparison") in total)
        print node ids[node], ok ? "ok" : "not both totals of one process"; if (!ok) bad = 1 }
      exit bad || !NR }') || exit 1
```

### 2. The router's policy fields

Deploy the control-plane change (`scripts/deploy/rollout.sh` via
`.github/workflows/deploy-production.yml`) that turns on
`TR_FASTPATH_EDGE_HEARTBEATS=true` (leaving
`TR_FASTPATH_EDGE_HEARTBEAT_WORKSPACES` empty and
`TR_FASTPATH_EDGE_HEARTBEAT_PERCENT=0` so Go only compares beside Python
during step 13).

Before deploying:

- Confirm step 1 is complete on every fast-path node. The edge policy parser
  refuses unknown fields, so publishing `fastpath_edge_heartbeats` before
  every node runs the reader release breaks policy refreshes on older nodes.
- Confirm step 12's second marks (`TR_FASTPATH_MARKED_HEARTBEATS=true`) are
  already deployed across every serving revision. `Settings` refuses
  `TR_FASTPATH_EDGE_HEARTBEATS=true` without
  `TR_FASTPATH_MARKED_HEARTBEATS=true` (`src/trusted_router/config.py`), and
  the edge compares only second-marked streams and tells owner refusals apart
  by the `X-TR-Heartbeat-Refusal-By` header that step 12 turns on. Step 13's
  gate is read in the window of step 12's last size, which marks every
  workspace that it can (`docs/design/fast-admission-terminals.md`, sections 8
  and 8.1), if step 13's code and route at weight `100` are live before that
  size starts; otherwise it takes a window of its own after it. A tenth or a half
  does not satisfy step 13's gate.

After deploying:

- Confirm every region serves the new `trusted-router` revision:

  ```bash
  gcloud run services describe trusted-router --region=REGION --project=quill-cloud-proxy --format='value(status.traffic)'
  ```

- Confirm clean policy polls on the nodes (`fastpath_journal` has no policy
  parse errors) and no open `TR Fast path` alert.

### 3. Every node stops after its requests

A heartbeat may take 24 s (its 20 s Spanner budget plus 2 s rollback cleanup
and 1.5 s front-door wait), so a node that stops waits longer than that for
its requests (`Stopping` is 25 s in `fastpath/internal/service/service.go`),
its unit waits longer (`TimeoutStopSec` is 60 s), and the balancer drains it
for as long (`connection_draining_timeout_sec` is 60 s). Confirm both on
every serving node, and replace any node that says less:

```bash
systemctl show fastpath -p TimeoutStopUSec
gcloud compute backend-services describe tr-fastpath-edge-backend --global --project=quill-cloud-proxy --format='value(connectionDraining.drainingTimeoutSec)'
```

Both are a minute (`1min`, `60`).

### 4. The URL map script, alerts, and the zero-weight route

Deploy the control-plane scripts that read the split heartbeat route and edge
heartbeat 5xx before applying the split URL map:

- `scripts/fastpath/comparison_day.py` (`--of edge_heartbeat` reads the
  edge's heartbeat totals and diff lines) and
  `scripts/fastpath/settle_weight_gate.py` (`--route heartbeat`).
- `scripts/deploy/service_surface_url_map.py` (preserves live settle and
  heartbeat split rules verbatim once applied while keeping the existing map
  between merge and apply).
- `scripts/deploy/assert_no_billing_5xx.sh` and
  `scripts/deploy/billing_5xx_lease_headroom.py` (count edge-originated and
  balancer-originated heartbeat 5xx on `tr-fastpath-edge-backend` and
  `trusted-router-control-terminal-c1-backend`, paired by trace and path with
  Cloud Run's entries and failing closed on unreadable entries).
- `scripts/deploy/gateway-alerts/billing-5xx.yaml` (reconciled live via
  `bash scripts/deploy/gateway_reliability.sh --apply` or
  `.github/workflows/gateway-reliability.yml`).
- Logging (`infra/logging_sampling.tf`, `infra/control_terminal_backend.tf`,
  `infra/fastpath_edge_backend.tf`): both backends already log every request
  without backend-side sampling and keep every heartbeat answer of 400 or
  more, every call of 1 s or longer, every answer the backend did not send,
  and a tenth of the quick successes.

Before applying the zero-weight route in `infra/control_lb_url_map.tf`:

- Confirm `fastpath_edge_heartbeat_weight = 0` in
  `infra/fastpath_edge_backend.tf` and `terminal_c1_route_enabled = true` in
  `infra/control_terminal_backend.tf`.
- Confirm `"TR Gateway: billing path 5xx"` has been reconciled with the
  heartbeat clause on both `tr-fastpath-edge-backend` and
  `trusted-router-control-terminal-c1-backend`.
- Check live Cloud Armor 429s on `tr-fastpath-edge-backend` against rule
  1150's 12,000 requests/min per-IP ceiling
  (`google_compute_security_policy.legacy_edge` in `infra/cloud_armor.tf`):

  ```bash
  gcloud logging read \
    'resource.type="http_load_balancer" AND resource.labels.backend_service_name="tr-fastpath-edge-backend" AND httpRequest.status=429' \
    --project=quill-cloud-proxy --freshness=1h --limit=50 \
    --format='table(timestamp,httpRequest.remoteIp,httpRequest.requestUrl,jsonPayload.statusDetails)'
  ```

After `infra-apply.yml` applies the route (plan:
`0 to add, 1 to change, 0 to destroy` on `google_compute_url_map.control`,
removing `/internal/gateway/heartbeat` from rule 4 and appending the weighted
heartbeat rule at index 8):

- Read back the live URL map and confirm `/v1/internal/gateway/heartbeat`,
  `/v1/internal/gateway/settle`, and both refunds stay on the plain
  `trusted-router-control-terminal-c1-backend` rule, `/internal/gateway/settle`
  keeps its weighted rule at index 7, and `/internal/gateway/heartbeat` has
  `routeAction.timeout.seconds = 24` with weights `100` on
  `trusted-router-control-terminal-c1-backend` and `0` on
  `tr-fastpath-edge-backend` (never `trusted-router-control-backend`):

  ```bash
  gcloud compute url-maps describe trusted-router-control-map --global --project=quill-cloud-proxy --format=json
  ```

- Confirm zero balancer timeout (504 `backend_timeout`), other
  balancer-generated 5xx, or edge 502 entries appear for
  `/internal/gateway/heartbeat` on either backend. At weight `0` all
  unversioned heartbeats still go to
  `trusted-router-control-terminal-c1-backend`, so reading both backends
  catches a 24 s `backend_timeout` there too. A nonzero exit of the read is a
  failed read; if 50 rows are returned, rerun in smaller windows so nothing
  is cut off by the limit:

  ```bash
  gcloud logging read \
    'resource.type="http_load_balancer" AND (resource.labels.backend_service_name="tr-fastpath-edge-backend" OR resource.labels.backend_service_name="trusted-router-control-terminal-c1-backend") AND httpRequest.status>=500 AND httpRequest.requestUrl=~"^https?://[^/?#]+/internal/gateway/heartbeat([?].*)?$"' \
    --project=quill-cloud-proxy --freshness=1h --limit=50 \
    --format='table(timestamp,resource.labels.backend_service_name,httpRequest.status,jsonPayload.statusDetails,httpRequest.latency,trace)'
  ```

### 5. Steps of the weight, and the way back

This route is raised, read and taken back by the commands of "Raising the
settle route weight", steps 5 and 6, with its own names in them. This writes
them out, to `$HOME/.tr-heartbeat-weight/steps.md`, from the page as it is in
this checkout, less the parts that hold for settles alone:

```bash
(set -o pipefail; mkdir -p "$HOME/.tr-heartbeat-weight" || exit 1
  awk '
    /^## / { on = 0 }
    /^### 5\. Steps of the weight$/ { on = 1 }
    /^Materiality: / || /^Each settle that was counted apart / || /^- \*\*The route keeps its 24 s/ { cut = 1 }
    /^Hold weight `0` for an hour/ || /^### / { cut = 0 }
    on && !cut' docs/runbooks/fastpath-deploy.md |
    sed -e 's/settle/heartbeat/g' -e 's/Settle/Heartbeat/g' -e 's/SETTLE/HEARTBEAT/g' \
      -e 's/step 11/step 14/g' -e 's/step 10/step 13/g' \
      -e 's/TR Gateway: heartbeat/TR Gateway: settle/g' \
      -e 's/heartbeat_weight_gate\.py/settle_weight_gate.py/g' \
      -e 's#python3 scripts/fastpath/settle_weight_gate\.py#& --route heartbeat#' \
      -e 's/--of heartbeat /--of edge_heartbeat /' \
      -e 's/that was counted apart or that differs/that differs/' \
      -e 's/ OR jsonPayload\.MESSAGE=~"(\^| )fastpath\[\.\]heartbeat_apart "//' \
      -e 's/ --apart apart\.txt//' -e 's/nodes\.txt/heartbeat_nodes.txt/g' \
      -e 's/served\.txt/heartbeat_served.txt/g' -e 's/passes\.log/heartbeat_passes.log/g' \
      -e 's/served_raw\.txt/heartbeat_served_raw.txt/g' > "$HOME/.tr-heartbeat-weight/steps.md.tmp" &&
    test -s "$HOME/.tr-heartbeat-weight/steps.md.tmp" &&
    mv "$HOME/.tr-heartbeat-weight/steps.md.tmp" "$HOME/.tr-heartbeat-weight/steps.md"
) || exit 1
```

Follow that file. Its state is in `$HOME/.tr-heartbeat-weight`, and the files
that its counted day writes beside it have names of their own, so the two
routes' reads do not touch each other's. At most one of the two weights changes
in an hour: a step of either needs the other route's last hour met.

What is left out of it, for this route:

- **Materiality.** The limits are the settle route's. The gateway sends a
  heartbeat within an answer and passes on no more of it until the reply is
  there or its budget is over (`defaultHeartbeatBudget`, 5 s, in
  `quill-cloud-proxy` `enclave-go/cmd/enclave/stage_d.go`), once in ten seconds
  or 256 tokens, so what the edge adds is a pause of that length in the answer,
  and what is not material at a settle's end is not material here. Python's
  own answer, a 503 that asks for another try among them, is the same on
  either path.
- **What the comparison counts apart.** A heartbeat that differs has a line
  (`fastpath.heartbeat_differs`); one counted apart has none, so the counted
  day has no list of them to look up (section 8.1 of the design). An owner's own refusal
  (`owner_refused`), a retry (`owner_retry`, `retry`), a row that changed in
  between (`row_changed`) and no answer from Python (`unanswered`) are no
  differences; `gap.*`, `failed.*`, `answered`, `asked.*` and
  `passed.no_rules` fail the day
  ([fastpath-terminal-counts.md](fastpath-terminal-counts.md), "`edge_heartbeats`").
- **The route's 24 s at weight 0.** It stays, as the settle route's does, and
  goes only with the weighted rule, whose assertions are in the same four test
  files, and whose weight `fastpath_compared`'s `heartbeat` reads
  (`infra/fastpath_alerts.tf`): `on = false` in its place, there and in
  `tests/test_fastpath_standing_comparison.py`.
- **A release from before step 12's readers** (`f2d71bb2e`) is not given to a
  node by the way back alone: "Stopping heartbeat marks, and going back" comes
  first.

The comparison's window for step 14 is one at weight `100` in which step 12 marks
every workspace that it can, from its start on: within step 12's last size, or
after it. A tenth or a half is not enough, however busy. The synthetic
match, the calendar and the faults have passed on the releases it runs, and
one that changes the path compared starts them and the window again
(`docs/design/fast-admission-terminals.md`, section 8.1).

Go on to step 14 (`TR_FASTPATH_EDGE_HEARTBEAT_WORKSPACES` and
`TR_FASTPATH_EDGE_HEARTBEAT_PERCENT` in `scripts/deploy/rollout.sh`) only once
`comparison_day.py --of edge_heartbeat` has exited 0 for such a window (its end
as `--end`), with nothing paged in it (section 4.6) and none of its latencies
passed ("Answering heartbeats").

## Turning the edge policy and the decide shadow on

The edge polls Python's signed edge policy
(`docs/design/fast-admission-e2-decide.md` section 4) on a node whose
metadata names `fastpath-edge-policy-url` beside the routing snapshot's
four attributes, and runs the full-response decide shadow (G10) when
`fastpath-edge-decide-shadow` is `true` as well; the startup script passes
`-edge-policy-url` and `-edge-decide-shadow`, and refuses either without
what it needs (the snapshot, the URL on the edge's upstream, the policy for
the shadow). Only a script from stage I1 on reads them, so they reach the
fleet as the snapshot's did: nodes 7 and 8 added beside 5 and 6, which are
then drained, leave the backend one apply before their removal, and are
removed.
From stage I2's script on, `fastpath-edge-decide` is read the same way and
passes `-edge-decide`, the decide path (`fastpath-edge-decide.md`); nodes
7 and 8 run I1's script, which does not read it, so it reaches the fleet
as I1's attributes did: nodes 9 and 10 added beside 7 and 8 with the
attribute `false`, 7 and 8 then drained, out of the backend one apply
before their removal, and removed. A node added under a new name has its
edge instance group and its backend entry from the apply that adds it,
and the balancer sends to it only once the health check reports it
`HEALTHY`, which it does once the node's edge serves: check that, and start
the pilot's watches and audit loop on the new node ("Turning the edge
on"), before the old node is marked leaving. The switch to `true` is a
later metadata change, taken as the shadow's is (below).
Python publishes the policy first (`EDGE_POLICY_PUBLISH_ENABLED` in
`rollout.sh`); until then the poll answers 404 and the edge keeps polling,
admission unaffected. The shadow is turned on only once the policy has been
held through a measured soak: Cloud Run's instances each sign and cache
their own copy and polls are balanced across them, so a cold instance
answers 503 `compiling`, which the edge rides out on the copy it holds.
Turning it on, or off again, is a metadata change each node takes only when
its startup script writes the unit again, one node at a time, the other
serving: mark it leaving, wait for its leases and the balancer (below),
stop the unit (`sudo systemctl stop fastpath`), run the script again
(`sudo google_metadata_script_runner startup`, which writes the unit from
the current metadata and starts it), and read the running arguments from
the process. A reset is not enough: at boot systemd starts the unit from
disk with its old arguments, and the script leaves a running unit alone.

## Pinning a release

A pin is one change to `infra/fastpath.tf`: `local.fastpath_release` set to
a commit whose release `fastpath-release.yml` published, and that commit's
entry added to `local.fastpath_release_digests`. The entry carries two
sha256 digests, both read from the published release:

* `fastpath`, the `fastpath` line of the release's `SHA256SUMS`;
* `sha256sums`, the sha256 of the `SHA256SUMS` file itself.

```bash
gcloud storage cat gs://tr-fastpath-releases-quill-cloud-proxy/fastpath/COMMIT/SHA256SUMS
gcloud storage cat gs://tr-fastpath-releases-quill-cloud-proxy/fastpath/COMMIT/SHA256SUMS | sha256sum
gcloud storage cat gs://tr-fastpath-releases-quill-cloud-proxy/fastpath/COMMIT/fastpath | sha256sum
```

The first prints the release's five digests, the second the `sha256sums`
value, and the third must print the digest on the first's `fastpath` line:
the binary published is the one its `SHA256SUMS` names. The entry:

```hcl
"COMMIT" = {
  fastpath   = "the digest on SHA256SUMS's fastpath line"
  sha256sums = "the sha256 of SHA256SUMS"
}
```

The same files are in `gs://tr-fp-releases-us-east4-quill-cloud-proxy`, for the
second region's nodes. The workflow writes that bucket after this one, so before
a pin that a node there is to take, the three commands print the same of it.

An entry stays while a rollback may return to its release. A pin whose
release has no entry, or a digest that is not 64 lowercase hex characters,
fails the plan (the precondition on the nodes and the load generator) and
`tests/test_fastpath_release_integrity.py`.

An older release, as the way back from a newer one, is pinned only above every
floor: 6 of "Stopping heartbeat marks, and going back", and "The releases do not go
back" of "Requests that do not stream". And while the routers let an async settle
have an activity (`TR_ASYNC_SETTLE_ACTIVITY`), it is one that reads it, or the
setting goes off first: the command, the way back and the wait after it are in "The
order" of `docs/design/async-settle-activity.md`.

The nodes and the load generator take the digests as the instance
attributes `fastpath-release-sha256` and `fastpath-release-sums-sha256`,
metadata applied in place like the pin. Since the change that added them,
the startup script downloads the release into a staging directory, checks
`SHA256SUMS` against `fastpath-release-sums-sha256`, each file against
`SHA256SUMS` and the node binary against `fastpath-release-sha256`, and
installs only when every check passes. On any difference, a `SHA256SUMS`
that is missing or unreadable, or a pin that is absent or malformed, it
installs nothing, does not write or start the unit, and says so in the
journal: `fastpath: release COMMIT failed verification: ...`. A new node
then stays stopped; a rebooted one keeps the binaries and the unit it had.
So a release prefix overwritten after its pin cannot change what a node
runs. A node keeps the script it was created with, so one created before
that script carries the attributes and reads neither; it verifies nothing
until it is replaced under a new name, as every script change reaches the
fleet ("Turning the edge on"). Which script a node runs is read from the
instance (`1` verifies, `0` does not):

```bash
gcloud compute instances describe NODE --zone=ZONE --project=quill-cloud-proxy \
  --format='value(metadata.startup-script)' | grep -c 'attribute fastpath-release-sha256)'
```

A pin whose release compares records (`CompareRecords` in
`service.Defaults()`) has `local.fastpath_record_compare = true` in the same
change, and one whose release does not has `false`:
`tests/test_fastpath_record_compare_alert.py` holds the two together. The pin
that turns it true is followed by "Turning the record comparer on" below.

The workflow never overwrites a published object: each upload carries
`--if-generation-match=0`, a run for an already published commit leaves a
byte-identical object alone and fails on one that differs, and
`SHA256SUMS` goes up last. The bucket keeps the generation an overwrite or
a delete replaced for a year (`gcloud storage ls -a` lists them) and every
live release indefinitely.

## Taking a pinned release

A node takes a release pinned in `infra/fastpath.tf` (`fastpath_release`)
when it is reset: its startup script downloads the release and writes the
unit. But the unit is enabled, so at boot systemd starts it from the
binary already on disk, the release before, about forty seconds before the
script installs the new one, and the script's `systemctl enable --now`
leaves a running unit alone. Until 2026-10-17 every reset left each node
running the release before its pin while `/opt/fastpath/release` and
the instance's metadata named the pin and the service reported active
(`docs/design/fast-admission-p1-results.md`). So the release a node runs
is read from its process, and a reset is followed by a restart.

**A release with holds needs its tables first.** From the release that
carries holds (`docs/design/fast-admission-widening.md` §11, PR 4), every
stop writes `tr_fastpath_workspace_hold`, and `disable-all` also
`tr_fastpath_kill`, in the same transaction as the switch: on a database
without those tables, `fastpathctl disable`, `fastpathctl disable-all` and
a `fastpathwatch` trip fail outright and turn nothing off. The tables come
only from `scripts/deploy/migrate_fastpath.sh`, which runs in the
control-plane deploy, while a release reaches the bucket on any green CI.
So before pinning any release carrying holds, and before using its
`fastpathctl` or `fastpathwatch` anywhere, find both
`tr_fastpath_workspace_hold: created` or
`tr_fastpath_workspace_hold: already present`, and
`tr_fastpath_kill: created` or `tr_fastpath_kill: already present`, in
the migration step of a successful control-plane deploy at or after the
merge. Until then, turn a workspace off with the `fastpathctl` of the
release before holds (`fastpath-turn-off.md`, "When disable fails").

**Never pin below the retirement guard release (`6cca24c2e`) once
`lease_id` has been written.** Once any node has run the release that
writes `lease_id` on leased authorization rows
(`docs/design/fast-admission-terminals.md` section 4.1, step 4), never
pin any node below `6cca24c2e`. An older retiring node does not check
`tr_gateway_authorization_by_lease`, so it can retire a lease underneath
an open row that already carries `lease_id`, and the later backfill for
rows missing `lease_id` cannot repair that row. This floor overrides
older rollback targets named in earlier sections of this runbook
(including `ffb606338`, a release before #2903, a release before the
publish-wait change, and any release below PR 4). Once the later full-heartbeat
or reaper releases of step 4 are active, roll back the reaper and the zero-reap
mark's writers on the router before rolling back any Go release, roll back the
router's heartbeat senders before their Go writers, and keep Go readers that
accept the newer records rather than pinning back to `6cca24c2e` (see
"Writing `lease_id` on leased rows: the release order" below).

**A release that answers `Unpublished` comes after the routers.** A front door
that has the field (`TerminalAnswer.Unpublished`) sends it with a settle that
`failed` since its full record was not acknowledged. A router or a settle drain
from before it takes no key that it does not know: it reads the answer as
broken, not as `failed`. So pin such a release only once every region's routers
and the settle drain (`trusted-router-settle-drain`) run a deploy that reads it.
Going back, the nodes go first.

For each node, one at a time, the other serving:

1. Mark it leaving and wait for its leases, as "For each node replaced"
   above: `sudo systemctl kill -s USR1 fastpath`, then `fastpathctl node
   ADDRESS` exiting 0, then the balancer saying `UNHEALTHY` of it
   (`gcloud compute backend-services get-health tr-fastpath-edge-backend
   --global --project=quill-cloud-proxy`) and 24 s more, the authorize
   route's timeout.
2. Stop it, and only then reset it:

   ```bash
   sudo systemctl stop fastpath
   gcloud compute instances reset NODE --zone=ZONE --project=quill-cloud-proxy
   ```

   The edge keeps the balancer's connections open while they are idle, and
   a node that leaves closes none of them. A process that stops closes its
   idle ones as it ends, and the balancer drops them. A reset closes
   nothing: the balancer keeps each connection for up to about ten
   minutes, and one that it sends a call on once the node is healthy again
   fails at once with 503 (`backend_connection_closed_before_data_sent_to_client`
   in its request log). The gateway tries an authorize up to three times,
   but in the roll of 2026-12-22, which reset without stopping, most calls
   to each node failed so for about a minute after it came back, and a few
   for minutes more.

   A reset is a hard reset: a change on the node's disk just before it,
   such as `systemctl disable fastpath`, may not survive it.
3. Wait for the startup script to finish (`systemctl show
   google-startup-scripts -p ActiveState` inactive, `/opt/fastpath/release`
   the pinned commit), then compare the running binary with the installed
   one:

   ```bash
   sudo sha256sum /proc/$(systemctl show fastpath -p MainPID --value)/exe /opt/fastpath/fastpath
   ```

4. If the two differ, as they will while the unit starts at boot, mark it
   leaving again, wait for `node` to exit 0 and the balancer to say
   `UNHEALTHY` of it and 24 s more, as in 1, and restart it onto the
   installed binary, then compare again:

   ```bash
   sudo systemctl kill -s USR1 fastpath
   ```

   and, once those waits are over,

   ```bash
   sudo systemctl restart fastpath
   ```

5. Check from the other node that it serves (`fastpathctl node ADDRESS`
   says `"State": "serving"` and `"Live": true` at a new epoch) and that
   its owner answers (`curl http://ADDRESS/owner/ping`, 204). Then wait
   for the balancer to say `HEALTHY` of it
   (`gcloud compute backend-services get-health tr-fastpath-edge-backend
   --global --project=quill-cloud-proxy`) before touching the next node,
   going back as going forward: the ring row and the owner can answer
   before the balancer sees the edge serving, and leaving the other node
   then would leave the balancer no edge to send to.

**A node of `us-east4` while its cell is on trial** is behind no balancer, which
says nothing of it. Leave out the waits for `UNHEALTHY`, for `HEALTHY` and of 24 s,
do all else as above, and read a new passing line of its minute check instead ("The
second region's check") before going on. It is marked and stopped like the others:
its own check gives it leases.

**While `us-east4` has a node, the pinned release takes the command of that check**:
its `fastpath/testdata/cell_check_command_v1.json` is the unit's
(`tests/test_fastpath_cell_check.py` holds it). To go back to a release without that
file, give up that cell first, in the order of section 7 of
`docs/design/fast-admission-regions.md`: its nodes are gone before the pin changes.
Gone is deleted, not only switched off: a change takes them out of
`google_compute_instance.fastpath_node` (`infra/fastpath.tf`), and is applied by hand,
since the workflow refuses a plan that deletes (`infra/README.md`, "Every apply
re-asserts the whole root"). The same change takes them out of the tests that name the
fleet, `tests/test_fastpath_edge_decide_cache_wait.py` and
`tests/test_fastpath_marked_settles_fleet.py`.

## A flag the unit passes

The unit starts the pinned release's command with the flags in
`infra/fastpath_node_startup.sh.tftpl`, and a flag that command does not
take stops it before either role starts, on both nodes, restarted into the
same refusal. So a new flag lands with or after the pin of a release that
takes it, never before: `tests/test_fastpath_p1.py` holds the unit's flags
to the command of the release `infra/fastpath.tf` pins.

A node keeps the startup script that it was made with, so a new flag reaches the
fleet by new nodes alone.

**`-write-settles`, on every node since 19 and 20.** A node without it
finishes a pack as it always did, and knows nothing of `tr_lease_quarantine`. If a node with it kept a
settle there and stopped before it told of it, and one without it then finished
the pack, no alert says so. So the two kinds do not part unread, and a node that
goes is switched off, not only stopped: a machine that is off starts nothing at a
boot, and its state is the Compute API's to say, whatever its logs do.

**The order, whichever way the flag goes.** The nodes that take over serve
first. Then each node that goes, one at a time:

1. It is marked leaving by its own process (`sudo systemctl kill -s USR1
   fastpath` on it), and the next waits until `fastpathctl node ADDRESS` exits
   0, the balancer says `UNHEALTHY` of it, and 24 s more have passed, the
   authorize route's timeout.
2. It is switched off (`gcloud compute instances stop`), and its `describe`
   says `TERMINATED`. Nobody starts it again.
3. Only then is what it left read, as after a forced exit: `fastpathctl leave
   ADDRESS`, then `fastpathctl closed ADDRESS` until it exits 0, before the next
   node is touched. `leave` on a node whose process still runs fences its row,
   and its next heartbeat can fail and restart it.

Ten minutes after the last of them says `TERMINATED`, `tr_lease_quarantine` is
read whole, and each row is dealt with as its `settle_quarantined` says
(`fastpath-alerts.md`). Their groups leave the edge's backend before their
machines are removed, each machine by a change of its own; after each removal
`fastpathctl closed ADDRESS` exits 0 again, and ten minutes after the last one
the table is read whole again. It is read whole once more before the first
workspace is marked after a hand-over: a process that stays can keep a settle
of a pack that a node which went finished, and tell of it to nobody.

**Marks wait for every auditor to have the flag.** A node without it finishes a
marked settle's pack without its settlement rows (it still publishes the
outcomes and writes the records). So nobody is marked
(`fastpath_settle_mark_workspaces`, `fastpath_settle_mark_percent`) while a node
without the flag runs, one that is leaving included, until it is off. Going the
other way, the marks go off first and the way back of
`docs/design/fast-admission-terminals.md`, section 4.1 ("To roll back past a
reader"), is followed to its end, no marked row open and no follow-up row
pending, before the first node without the flag serves.

**Nor is a router given a setting that a node refuses.** With
`TR_FASTPATH_MARKED_SETTLES` the routers name a call's row to the front door, for
a workspace that is not marked as much as for one that is, and with
`TR_FASTPATH_HEARTBEAT_RULES` a heartbeat carries more. A node of a release
older than the one whose entry in `infra/fastpath.tf` takes each refuses it, and
a call that meets that node is refused there. So each setting is off in every
region before such a node serves, and is turned on only once none does.

The hand-over of December 2026, 17 and 18 to 19 and 20, did this step by step,
up to the read before the first mark, with its gates and the test that held them
(`tests/test_fastpath_hand_over.py`). Both are in this file's history, from
#3754 until their removal, and a hand-over in either direction starts from a
copy of them read again against the releases of its time.

## The nodes' database role

The nodes read and write rows and never change the schema, so their account
holds `trustedRouterFastpathData` (`infra/fastpath.tf`) and not
`roles/spanner.databaseUser`, which also changes it. The role reaches every
table. It takes the place of the other in three steps, since both nodes have
one account and a right it lacked would stop both:

1. An owner creates the role, before the change that imports it merges:

   ```bash
   gcloud iam roles create trustedRouterFastpathData --project=quill-cloud-proxy --title="TrustedRouter fast path data" --description="Read and write rows of the database; no schema, no IAM, no backups." --stage=GA --permissions=spanner.databases.beginOrRollbackReadWriteTransaction,spanner.databases.beginReadOnlyTransaction,spanner.databases.read,spanner.databases.select,spanner.databases.write,spanner.sessions.create,spanner.sessions.delete,spanner.sessions.get
   ```

   The apply then gives it to the nodes beside the role they have.
2. **See that it is enough, on an account that has nothing else.** A load run
   from the load generator's machine is given this role and no other of the
   database (`fastpath-p1.md`, "Before a run", step 3). A run that ends well
   only reads: the workspace is turned on from a serving node, and stays on. So
   make the run that its spend ceiling stops (`-max-spend 1`, among the stops
   exercised there), since it writes: its watch turns the workspace off and
   revokes its leases. Go on once that run has ended with exit 3 and an answer
   with `turned_off_at`, and `fastpathctl status` on a serving node says that
   the workspace is off.
3. Remove `google_spanner_database_iam_member.fastpath_node_database` from
   `infra/fastpath.tf`. An apply refuses a plan that deletes, so an owner
   applies that one by hand. For ten minutes after it, watch both nodes'
   journals for `PermissionDenied` and the balancer for `HEALTHY`. **The way
   back** is the binding again, by hand at once:

   ```bash
   gcloud spanner databases add-iam-policy-binding trusted-router --instance=trusted-router-nam6 --project=quill-cloud-proxy --member=serviceAccount:tr-fastpath-node@quill-cloud-proxy.iam.gserviceaccount.com --role=roles/spanner.databaseUser --condition=None
   ```

## The nodes' internal port

Port 8080 of a node takes authorizes, settles and refunds without a credential
of its own. `infra/fastpath_door_firewall.tf` lets the services with the tag
`tr-fastpath-client`, the nodes and the load generator connect to it, and refuses
everyone else on the network.

**A service that calls a node needs the tag.** Its deploy script gives it, as
those of the router and of the settle drain do. Without it each of its calls to a
node fails by timeout.

**No traffic goes to a revision without the tag.** The routers have it since
2026-12-24. This prints the tags of a revision:

```bash
gcloud run revisions describe REVISION --region=REGION --project=quill-cloud-proxy --format='value(metadata.annotations."run.googleapis.com/network-interfaces")'
```

Where an older one has to serve again, open the port first.

**Opening it, at once:**

```bash
gcloud compute firewall-rules update tr-fastpath-door-closed --project=quill-cloud-proxy --disabled
```

**Any run of the workflow "Terraform static infrastructure" on main closes it
again.** A merge starts one if it touches a path in the `push` list of
`.github/workflows/infra-apply.yml`, which is more than `infra/`, and so does a
person who starts it by hand. So wait for one that is on its way, open the port
after it, and have nobody merge or start another until a change has set
`fastpath_door_closed` to false in `infra/fastpath_door_firewall.tf`, and
`test_the_port_is_closed_to_everyone_else` with it. That change's own apply
leaves the port open.

**To see that it works**, this asks a node from two jobs on the network, one with
the tag and one without. Each first waits until it reaches the node's edge port,
which no rule here is about, so that a job whose network is not up yet does not
look like a closed port:

```bash
NODE="$(gcloud compute instances describe tr-fastpath-23 --project=quill-cloud-proxy --zone=us-central1-c --format='value(networkInterfaces[0].networkIP)')"
IMAGE="$(gcloud run services describe trusted-router --region=us-central1 --project=quill-cloud-proxy --format='value(spec.template.spec.containers[0].image)')"
PROBE='import time, urllib.error, urllib.request
def ask(url, tries):
    for _ in range(tries):
        try:
            return urllib.request.urlopen(url, timeout=5).status
        except urllib.error.HTTPError as error:
            return error.code
        except OSError as error:
            why = error
            time.sleep(1)
    return why
print("edge", ask("http://NODE:8081/internal/gateway/edge/health", 30), "- internal port", ask("http://NODE:8080/owner/ping", 1))'
JOB="tr-fastpath-port-probe-$(date -u +%H%M%S)"
for TAG in --network-tags=tr-fastpath-client --clear-network-tags; do
  gcloud run jobs deploy "$JOB" --project=quill-cloud-proxy --region=us-central1 --image="$IMAGE" \
    --network=default --subnet=default --vpc-egress=private-ranges-only "$TAG" --tasks=1 --max-retries=0 --task-timeout=5m \
    --command=/app/.venv/bin/python --args="^@^-c@${PROBE//NODE/$NODE}" --execute-now --wait --quiet
done
gcloud logging read "resource.type=\"cloud_run_job\" AND resource.labels.job_name=\"$JOB\" AND textPayload:\"internal port\"" --project=quill-cloud-proxy --freshness=1h --format='value(timestamp,textPayload)'
gcloud run jobs delete "$JOB" --project=quill-cloud-proxy --region=us-central1 --quiet
```

It prints two lines, the newest first. Read the logs again if one is missing.
The run with the tag, the older line, says `edge 200 - internal port 204`, and
the one without it `edge 200` and a time-out. An `edge` that is not 200 says
nothing of the port.

## Turning the record comparer on

The record comparer (`docs/design/fast-admission-terminals.md` section 8, step
7; `fastpath-alerts.md`, "The record comparer") runs on every node of a release
whose defaults have it, with no flag in the unit. Whoever owns the ring key
`record-compare` reads. The policy on its lines' absence goes on with the pin
(`local.fastpath_record_compare`), and cannot see a comparer that never began:
an absence is only of a series that had a point after the policy was last
changed. So the literal set `true` proves nothing by itself, and the gate below
is what does. In order:

1. Apply the pin with `local.fastpath_record_compare = true`. The policy is on
   from here and sees nothing yet.
2. Restart every us-central1 node onto the release ("Taking a pinned release"), and
   read from each one's process that `-compare-records=false` is not in its arguments
   (a node of another region has it on purpose).
3. **Gate: a line from the owner, counted after the policy was changed.** A node
   that takes the key begins to read the hour before within a minute or two, and
   writes a window's line once it has read it, at most 200 packs and settles a
   second: the command in `fastpath-alerts.md`, "The record comparer", has a line
   from a node on the new release that soon after, seconds for a quiet window and
   minutes for one of tens of thousands of settles. Then the metric has it too,
   which takes a few minutes:

   ```bash
   gcloud monitoring policies list --project=quill-cloud-proxy \
     --filter='displayName="TR Fast path: record comparer, no window read"' \
     --format='value(enabled,mutationRecord.mutateTime)'
   curl -sS -G -H "Authorization: Bearer $(gcloud auth print-access-token)" \
     https://monitoring.googleapis.com/v3/projects/quill-cloud-proxy/timeSeries \
     --data-urlencode 'filter=metric.type="logging.googleapis.com/user/fastpath_record_compare_window"' \
     --data-urlencode "interval.startTime=$(python3 -c 'import datetime as d; print((d.datetime.now(d.timezone.utc) - d.timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ"))')" \
     --data-urlencode "interval.endTime=$(python3 -c 'import datetime as d; print(d.datetime.now(d.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))')" \
     | jq '.timeSeries[]?.points[0]'
   ```

   The step is done once the policy is enabled and a point with a value above 0
   ends after its `mutateTime`. No line in twenty minutes means that the owner
   does not compare, or is too slow for what it reads: read its lines
   (`fastpath-alerts.md`) before going on. Any later change of the
   policy needs the second half again.

## Turning the full record on

`TR_FASTPATH_FULL_RECORD` makes Python send, with each leased settle, the record
that the comparer compares (`docs/design/fast-admission-terminals.md` section 8,
step 7). A service that has it off sends a short one, which nothing is compared
of, and nothing pages for but work done late. So the step is not done until every service that
settles has it on. In order:

1. Every node and the load generator run a release whose defaults send origins
   (above, what refuses one), and the gate of "Turning the
   record comparer on" has passed.
2. Roll the routers of every region out with the setting on:
   `TR_FASTPATH_FULL_RECORD=true` in `scripts/deploy/rollout.sh`, which
   `test_setting_defaults_false_and_rollout_turns_it_on` in
   `tests/test_fastpath_full_record.py` holds there.
3. Deploy the settle drain, which copies the setting as it is deployed.
4. **Gate: every revision that serves has it on.** Each line ends `['true']`:

   ```bash
   (set -o pipefail
   for at in trusted-router/us-central1 trusted-router/us-east4 trusted-router/europe-west4 \
     trusted-router/southamerica-east1 trusted-router-settle-drain/us-central1; do
     rev=$(gcloud run services describe "${at%/*}" --region="${at#*/}" --project=quill-cloud-proxy \
       --format=json | python3 scripts/deploy/resolve_active_revision.py) || exit 1
     said=$(gcloud run revisions describe "$rev" --region="${at#*/}" --project=quill-cloud-proxy \
       --format=json | python3 -c 'import json,sys; print([v.get("value") for v in json.load(sys.stdin)["spec"]["containers"][0]["env"] if v["name"]=="TR_FASTPATH_FULL_RECORD"])') || exit 1
     echo "$at $rev $said"
   done) || exit 1
   ```

   The regions are `TR_CONTROL_PLANE_REGIONS` in `scripts/deploy/_lib.sh`. The
   loop stops at one that is refused, which has traffic on two revisions, and is
   run again once its rollout ends. This reads where requests go. The settle drain works without
   any, so also check that the revisions before have drained away, its own above
   all: one that still runs can settle what it had claimed with a short record.
5. **Gate: no short record of Python's.** In the comparer's lines
   (`fastpath-alerts.md`, "The record comparer"), two windows, one right after
   the other, that began after the last revision without the setting had
   drained away, each have a line with `complete=true`, `compared` above 0, and no
   short record of Python's: `short` is the same as `short_load`, or each of the
   others is one that was too large. Each has a `fastpath record compare short:`
   line, whose `authorization_id` is then in a service's `fastpath full record
   too large, sent short` (the same section has both commands). One that a
   service names as `fastpath full record not made, sent short` is a fault in
   that service, which is mended first. When a window fails, the two are looked
   for again from the one after it:
   - `settles` the same as `short_load` is a window without traffic of the fast
     path's. It shows nothing, and is no fault. With more settles than that,
     `compared=0` is a window of nothing but short records if `settles` is the
     same as `short`, and Python's are read as below. If it is not, records or
     rows are missing (`record_missing`, `row_missing`), which has its own alert.
   - A short record that no service names, as too large or as not made, was sent
     by a revision that had the setting off. It was sent no later than `terminal_at` of its
     row in `tr_gateway_authorization`, read by its key, `authorization_id`. If
     that is before the last such revision stopped, its work was done late, and
     nothing is to be done but to wait for the next two. If it is after, go back
     to 4: either one still serves, or the drain settled the row late, and then
     the next windows have none.
   - More than 20 of Python's in a window is not all of them named, and is a
     revision without the setting until shown otherwise.

   A day that counts begins no earlier than the first of the two.

A later deploy of any of these is read again by 4. The setting goes off in the
order that a rollback has (above).

## Marking settles

A settle whose authorization was marked when it was admitted is recorded by its
lease's auditor, in place of Python (`docs/design/fast-admission-terminals.md`
section 4.1, and section 8, step 8). A row keeps the mark that it was admitted
with, so no setting changes one that is open. Whom new marks go to is
`TR_FASTPATH_SETTLE_MARK_WORKSPACES` and `TR_FASTPATH_SETTLE_MARK_PERCENT`, in
`scripts/deploy/fastpath_lists.sh`.

**Everything that reads a mark is live before the first one.** In order:

1. The table `tr_settle_followup` and its index are there
   (`scripts/deploy/migrate_fastpath.sh`, which says `already present`).
2. Every node is one whose unit passes `-write-settles`, on a release that
   writes settles, and the load generator has that release. A node keeps the unit
   that it was made with, so these are new nodes, and the old ones have stopped
   ("A flag the unit passes" has the order).
   Until this is so on every one, no router has `TR_FASTPATH_MARKED_SETTLES` on: with it
   a router's calls name their row, which an older front door refuses.
   **Gate:** on every node `/opt/fastpath/release` is the pin, the binary that
   runs is the installed one (step 3 of "Taking a pinned release"), and this
   prints `-write-settles` once and exits 0 (it prints every argument of the
   running command that has `write-settles` in it, and exits nonzero unless
   there is one, the bare `-write-settles`, in the place that the unit gives
   it: after the seven flags that the unit passes before it, each with its
   value):

   ```bash
   (set -o pipefail; sudo cat /proc/$(systemctl show fastpath -p MainPID --value)/cmdline | tr '\n\0' '\r\n' | awk 'BEGIN { split("-roles -address -region -database -project -key-secret -topics", want, " ") } NR % 2 == 0 && NR <= 14 && $0 != want[NR / 2] { bad = 1 } /write-settles/ { print; n++; at = NR; ok = ($0 == "-write-settles") } END { exit !(n == 1 && ok && at == 16 && !bad) }')
   ```

   A flag that takes a value takes the next argument whatever that is, so a
   `-write-settles` in another place can be a value that some flag took, and
   writes nothing. An argument ends at its NUL, so a line's end within one is
   made a carriage return before the NULs are made lines' ends: it begins no
   argument of its own. The line runs in a shell of its own with `pipefail`,
   so a read of the arguments that failed, also after it gave some of them,
   makes it exit nonzero. `tests/test_fastpath_marked_settles_fleet.py` holds the
   unit to the same lines, and the pinned release to reading them so.

3. The routers of every region roll out with `TR_FASTPATH_MARKED_SETTLES` and
   `TR_FASTPATH_SETTLE_FOLLOWUPS` true and nobody marked, and then the settle
   drain is deployed, which copies both.
   **Gate:** the loop of "Turning the full record on", step 4, with each of the
   two names in place of `TR_FASTPATH_FULL_RECORD`, prints `['true']` for every
   service, and no instance of a revision before is left ("Stopping, and going
   back", step 6, has the read). Then the drain has run. The fleet page is the
   public service's, which is deployed after the routers and takes
   `TR_FASTPATH_SETTLE_FOLLOWUPS` from the revision of theirs that serves
   (`scripts/deploy/public_surface.sh`): a process lists the drain's heartbeat
   only with the setting. So, once that deploy has ended:

   ```bash
   curl -sS https://trustedrouter.com/fleet.json \
     | jq '.data.heartbeats[] | select(.name == "scheduler:settle-followups")'
   ```

   It prints one row, whose `last_beat_at` is of the last ten minutes. No row
   is a public service without the setting: its deploy has not ended, or it
   read a router's revision from before. A row with no `last_beat_at` has no
   pass that ended well written down: the drain has never run, a failure of
   the store's ended each pass that it made, or the write of its beat failed
   or has not reached the page's store yet. It is read again. The page calls
   it stale only once the process
   that serves it has waited for eleven minutes. The drain's own two alerts are
   in `fastpath-alerts.md`, "The settle follow-ups' lines".
4. Before the first mark, the rest of the gate of step 8 in the design: step 7's
   day has counted, and the calendar's cases, the faults and the models' corpus
   have passed on the releases that run (section 8.1).
5. Last, `tr_lease_quarantine` is read whole, by the read of "Stopping, and
   going back", step 7, from `""` on until a page has fewer than a hundred
   rows. A node with the flag keeps entries there from its first day, of
   settles that nobody marked, and an entry can be there that no alert told
   of. Each entry is taken as its `settle_quarantined` says
   (`fastpath-alerts.md`) and written down with its reason and what was done.
   Nobody is marked before this read is made and its entries are written down
   so. An entry that is found later, and is not among those, was not in what
   this read saw, which does not say when it was kept: a node can keep one
   while the pages are read, below the last id that a page ended at.

**Then mark**, each size by a change of `scripts/deploy/fastpath_lists.sh` and
its deploy to every region: a tenth (`10`), and then all (`100`). The
design's first size, one workspace by name, is not used for this step: the
owner chose to begin at a tenth (2026-12-22). Each size has its own numbers
and its own day, and all is marked only after the tenth's day has counted. A
hundredth of what a size would mark stays with
Python at every size, as the reference. A node takes the new list with its next
edge policy, within two minutes of the last region's deploy: a size begins
then, and the time is written down. The same deploy ends with the settle drain's,
which takes the list as the routers have it (`scripts/deploy/settle_drain_config.py`).
The drain's worker writes most leased settles' records, and until it is deployed
it counts the hundredth by the list before, which only lowers that count. A
size's numbers need, among the four below, a thousand settles that the
auditor wrote (1) and ten in the hundredth (4).

**A size has its numbers** (section 8.1 of the design) when all four are so of
the time from its start, S, to its end, E. S is the first tenth minute at or
after the size began: the start of a window, so that no window is partly the
size's. E is a later time that a person chooses, and is written down before
anything is read: a size does not end because the next is deployed, since the
next is deployed only once this one is closed off, and until then the list
stays as it is. The comparer's shares are of every settle on a lease, marked or
not, and do not show them: what each of the four is a count of is said with it.
A size is closed off as a day is ("Closing off a day, or a size", below), and 2
to 4 are read from that.

1. *The auditor wrote a thousand.* The marked rows that a settle ended, read as
   of S and as of E, are a thousand more: N is how many more. Before the first
   mark there is none.

   ```bash
   gcloud spanner databases execute-sql trusted-router --instance=trusted-router-nam6 \
     --project=quill-cloud-proxy --priority=low --timeout=30s --read-timestamp=2026-12-21T00:10:00Z \
     --sql="SELECT COUNT(*) AS written FROM tr_gateway_authorization@{FORCE_INDEX=tr_gateway_authorization_by_mark} WHERE lease_mark = 'settle' AND settled = TRUE AND finalization_outcome = 'settled'"
   ```

   with S, and then E, in place of the time. Each read is of the store as it
   was at that instant, so one that is made again, after a read that did not
   end in time, counts the same rows and no later one. The store keeps an
   instant for a day (`version_retention_period`): the read of S is made in the
   day after S and its number written down, and the read of E in the day after
   E. One that is asked for later is refused, and nothing stands in for it.

   It seeks the marks' index, which has nothing but marked rows, each until 30
   days after it ended, and reads how each ended by its key. The sizes are
   the step's first days, so the index has some tens of thousands of rows
   when this is read. A read that does not end in time shows nothing, and no
   other count stands in for it: one without `finalization_outcome` counts the
   holds that were released and refunded too, which no line of the comparer's
   takes off again.
2. *As many were compared, and none was counted as differing.* The close-off's
   `windows` command, given `--of N`, exits 0: every window that counts has a
   line with `complete=true`, and `differing`, `record_missing` and
   `row_missing` are 0 in each, and in every line of each
   (`fastpath-alerts.md`, "The record comparer"). The comparer reads every
   settle that a lease says won, a marked row's with the rest, so a complete
   window left none of its own out, and the windows have as many compared as N
   and the hundredth's ten beside them: with fewer, the command fails. That is
   a count, and it pairs no row of N with a comparison. A row is in the window
   in which its pack's work was done, and not in the one in which it was
   written. One that the auditor wrote before E can be in a later window, which
   is why the windows run on past E, to the one in which the close-off's last
   read was made. And one that was written just after S can be of a pack whose
   work another auditor had done just before S, in a window before the first
   that counts, which this gate does not read. A difference of a kind that the
   comparer takes for no fault is counted as compared and not as `differing`
   (`harmless`, `fastpath/internal/auditor/compare.go`), and this gate passes
   with those. So the gate says that the windows that count were whole, counted
   nothing as `differing`, `record_missing` or `row_missing`, and compared no
   fewer than N and the ten, and not that each row of N is among them.
3. *The windows' late records were no more than a hundredth of N.* By the same
   command, over the windows that count, its `late` is no more than a hundredth
   of N, and `over_2m` and `untimed` are 0 in each. A window's part of `late`
   is the most that any one of its lines shows of settles timed at 30 seconds
   or more that it has not said were short, a line that is not complete too:
   `over_30s` less `short_over_30s`, and less the settles that a reading which
   stopped had timed and had not yet said of whether their record is short
   (`settles` less `compared`, `record_missing`, `row_missing` and `short`),
   each of which is taken for a late short one. One whose record was missing is
   not taken off, though that record could have been short: `record_missing`
   fails the size by itself (2). A later line that shows fewer takes nothing
   back. A settle is timed to when its pack's work is done (`work_done_at`),
   which is once the work of every winner of the pack is done: for a marked
   settle that is no sooner than the first writing or keeping of it by an
   auditor (`settle_quarantined`), and can be later, since a winner's work is
   more than its rows (`fastpath/internal/auditor/pending.go`). As 2's count,
   this one is of the settles of the windows that count, and of no row of N by
   name: a row of N whose pack's work was done before S is in neither. So a
   marked settle with a full record that was timed is in `over_30s` where its
   pack's work was done 30 seconds or more after a front door began to publish
   it, whether the auditor wrote it or kept it; one that was not timed is in
   `untimed`, which fails the size by itself; and the time at which a mend
   writes a kept one's rows at last is in no count. What says that one was kept
   is its alert, or the table while its entry is there. That neither does is
   not to say that none was kept: an entry can go, and not every entry has an
   alert (`fastpath-alerts.md`, `settle_quarantined`). Any other late settle
   with a full record is in `over_30s` too, and one of the time after E. So the
   sum is of the late settles that the windows that count do not say were
   short, whoever's they are, held to a hundredth of N. It may fail a size for
   the others', and it does not say that 99 of each hundred rows of N were
   written in 30 seconds: a row of N that is in neither count can have been
   late. A marked settle whose record came short is taken away with the other
   short ones where it was late. The auditor writes none from a short record,
   and keeps it (`settle_quarantined`): that is not for this sum to say.
4. *The hundredth had ten, compared.* The routers and the drain's worker count
   each settle that they write of a row that the step would have marked but for
   its id, by the hour in which its request was admitted, in totals that each
   process writes whole once a minute (`fastpath-terminal-counts.md`,
   `settle_held_back`). One that they count as `settle_already_decided`,
   whose answer was the authorization's disposition and no win of its own,
   is not among them: the count is of no more than were written, and can be
   of fewer. The lines up to E are taken, and read:

   ```bash
   gcloud logging read 'resource.type="cloud_run_revision"
     AND textPayload:"metric=settle_held_back"
     AND timestamp>="2026-12-21T00:10:00Z" AND timestamp<="2026-12-21T12:00:00Z"' \
     --project=quill-cloud-proxy --limit=200000 --format='value(textPayload)' > held.txt \
     && lines=$(wc -l < held.txt) && test "$lines" -lt 200000 \
     && python3 scripts/fastpath/close_off.py held-back --from 2026-12-21T00:10:00Z \
     --to 2026-12-21T12:00:00Z --short 0 held.txt
   ```

   with S and E in place of the times, of the read as of `--from` and `--to`,
   and in place of the 0 of `--short` the `python_short` that the `windows`
   command printed: a record that Python sent short is not compared, and no
   line says whose it was, so each is taken off. It exits 0 with
   `compared_at_least` ten or more. The reader of these lines runs only if
   their read exited 0 and gave fewer lines than its limit, as the windows'
   does in "Closing off a day, or a size"; for a read that its limit cut off,
   read again with a higher `--limit`, and the same number in the `test`.

   The command takes each process's last line before E, and of it the hours
   that began ten minutes or more after S (`hours_from`). A lease lets a settle
   win only after it admitted the request, so a settle that was admitted after
   S is in a window of this size, however long after that its row was
   written; one that was admitted before S may be in a window before it,
   and is left out though it was written in the size. The ten minutes are for a
   router's clock, which is held far closer than that to the store's. The
   command refuses lines that are not whole, and a process whose total is lower
   in a later line than in an earlier one: a total only rises. The read gives
   the newest lines first, so one that failed, or that its limit cut off, can
   have lost the earlier line that shows a total to have fallen, and the reader
   does not run after such a read. With every line there the number is never
   too large. A size that has fewer waits for
   more: E is chosen again, later, and everything that is read of E is read
   again.

   The command also checks that every process reporting in the window reported
   at least once every ten minutes until it ended cleanly with `last=1` or the
   window ended, and that the window has no ten-minute span with no process
   reporting. A reporting gap fault (`says nothing from` or `no process reports
   from`) means the window does not count: inspect the service's Cloud Run logs
   to see whether an instance crashed without draining, the flusher stalled, or
   log lines were dropped, fix the cause if needed, and start a new window with
   S after the gap and a later E, reading all of the size's gates again.

### Traffic of our own

A size counts what customers happen to send, and a step that few of them use can
wait a day for its thousand. `scripts/fastpath/bake_traffic.py` sends small
requests of ours through the public gateway, so that it need not:

```bash
python3 scripts/fastpath/bake_traffic.py --key-file "$KEY_FILE" --routes messages \
  --models openai/gpt-oss-20b,z-ai/glm-5.3-flash,qwen/qwen3.7-flash \
  --without picture,picture_result --hours 4 --every 5 --most-dollars 2
```

`KEY_FILE` holds one key of our own workspace and nothing else. The workspace
must be one that the fast path has (`fastpathctl -database "$DB" status
WORKSPACE` exits 3 and says enabled) and whose requests get a ticket. Send a few
first, and go on only when their authorizations' rows give the step's own reason
(`stage_d_reason`) and their settles come by `async-v1`. The reason is
`leased_messages` for every Claude-style request, and `leased_not_streaming` for
the chat and Responses requests that don't stream. The script sends each kind on
those two routes streamed as well. Such a request belongs to no step here:
leave it out when you look for the step's reason, and it adds nothing to the
step's thousand. It isn't left out of anything else: the closing looks at every
settle, and a difference or a failure of a streamed one counts against the size
as any other's does. One with a picture gets a ticket only where
`TR_ASYNC_SETTLE_IMAGE_INPUT` is on. A lease and a ticket alone
don't show it: while a step has a part of the workspaces only, the workspace can
be outside that part, and what it sends then counts for nothing. Do not make a
key for it, and do not use the load test's workspace, which must have none, nor
the workspaces of the probes, which the fast path leaves out.

Name models that answer on every route that is named. The script leaves out what
a model's catalog entry doesn't take (pictures, tools, a long request), but the
compact catalog, which it reads, doesn't say which routes a model answers on, and
a request that the gateway refuses costs nothing and adds nothing. It takes no
model of ours (`trustedrouter/…`): some of them run in stages with a charge each,
and a later one can be refused after an earlier one was paid. The script names each request without a whole
answer and says every hundred requests how it goes. When the gateway asks it to
wait (`Retry-After`), it waits so long before the next one, or until its time is
over. It stops at the time, or once
the replies say that they cost `--most-dollars` together. It also stops, with exit
code 1, after eight in a row without a whole answer, or five in all that don't
say what they cost. A refusal with a 4xx is not one of the five: it costs
nothing. So a run can pass the limit by what its last request cost and by those
five. Each request asks for an answer of 400 tokens at most, which is no limit of
what is billed: some providers count more, such as the steps that a model of
theirs took by itself. Look at the workspace's usage whenever the last line has a
`no cost told`, also after a run that ended with 0.

- *It adds to a size and replaces nothing of it.* E, the thousand, the
  hundredth's ten and the closing off stay as they are, and E is written down
  before anything is read. The requests are few kinds from one workspace, so a
  size that they filled says less of what customers send than one of
  customers', and the thousand is not the reason to widen a step by itself:
  look at the kinds too.
- *It makes kinds of settle that no customer has sent*, and every kind has its
  case in the corpus before a size begins. The kinds of the older wire can be
  made at any time. Those of `async-v1` on a route that has no tickets yet can
  only be made once the step's first percent is live, so S would pass before
  they are known. Then make a first run of twenty minutes or more with the kinds
  and the models of the later run, long enough for each of them to have its turn:
  the script says at its start how many kinds of request it has, and at its end
  how many it sent. Wait until the kinds are written (below), read them, add the
  new ones and check again as `fastpath-terminal-counts.md` says ("Check the day
  files against the corpus"), and take as S the first tenth minute after the last
  check that names none. S may be later than "A size starts at S" has it, and
  never earlier. A kind that turns up after S is added at once. The size goes on
  if the new case passes with no change of the code compared, and begins again
  after one ("Answering settles", 3 of "Before the first size"). The next size
  waits for the case either way.
- *A settle that Python saw is not in the logs yet.* Each process writes its
  kinds once a minute, so read them ten minutes or more after the run's last
  request. That makes a gap unlikely and proves nothing: no log says that every
  process has written all that it counted, a process that ended badly never does
  (`fastpath-terminal-counts.md`, "Each of the following is a limit on the
  evidence"), and of the log lines of fast requests that went well only a tenth
  is kept. A kind that was missed so is one that turns up after S, and is treated
  as above.
- *The kinds that are read are those of the settles that Python saw.* While the
  edge only compares, that is every one of a step. Once the edge answers the step
  it is a sample: the hundredth that stays Python's, and besides it the settles
  that are unmarked, came by the older wire, or were asked of the edge and not
  answered. So a check that names no new kind then doesn't show that all that the
  script sent has a case. Make the run of twenty minutes while the edge only
  compares.
- *It is in the statistics like a customer's.* The title that it sends
  (`TrustedRouter bake traffic`) keeps it out of nothing: its answers count for
  the providers' success, for their speed as well where the settle says how long
  the request took, and its tokens for the models. Look at those numbers with
  that in mind while it runs.
- *A picture on a Claude-style request* needs a gateway that passes it on.
  Take `--without picture,picture_result` out once every gateway in use does.

### Closing off a day, or a size

A window holds the packs whose work was done in it. A settle that the auditor
had not committed at an end E, or whose pack waited, is in a later window or in
none yet, so the windows up to E do not have all that was written before E
(`docs/design/fast-admission-terminals.md` section 8, step 7). A day that
counts and each size are therefore closed off after their end, the same way,
with S the start and E the end:

1. **The auditor has committed what the settle log took before E.** At some
   time T after E, a sample of the `auditor` subscription's
   `oldest_unacked_message_age` is less than the time from E to T. Some minutes
   after E, with E in place of the time:

   ```bash
   E=2026-12-21T12:00:00Z
   token=$(gcloud auth print-access-token) \
     && now=$(python3 -c 'import datetime as d; print(d.datetime.now(d.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))') \
     && curl -fsS -G -H "Authorization: Bearer $token" \
     https://monitoring.googleapis.com/v3/projects/quill-cloud-proxy/timeSeries \
     --data-urlencode 'filter=resource.type = "pubsub_subscription" AND metric.type = "pubsub.googleapis.com/subscription/oldest_unacked_message_age" AND resource.labels.project_id = "quill-cloud-proxy" AND resource.labels.subscription_id = "auditor"' \
     --data-urlencode "interval.startTime=$E" \
     --data-urlencode "interval.endTime=$now" \
     > age.json \
     && python3 scripts/fastpath/close_off.py age --end "$E" age.json
   ```

   It exits 0 and prints T (`at`) and the sample: the first after E that is
   less than the time since E, to the fraction of a second. It fails while
   there is none, and refuses an answer that is not whole or is of another
   project or subscription. This is us-central1's settle log. Each region with
   nodes has its own, also one whose nodes serve no customer: another's is read in
   the same way, with `auditor-REGION` in the query and `--region REGION`, and
   each has to pass. No `gap` page is
   open, and none of `a record the auditor
   cannot read`, `a record the auditor cannot apply` and `a record of a lease
   the store does not have`: a day or a size with one waits until that lease is
   recovered or that record read by hand.
2. **Nothing from before E waits to be decided.** One strong read after T, with
   E in place of the time in it, into a file of its own each time that it is
   made (`closeoff-1.json`, then `closeoff-2.json`, and so on):

   ```bash
   gcloud spanner databases execute-sql trusted-router --instance=trusted-router-nam6 \
     --project=quill-cloud-proxy --priority=low --timeout=30s --format=json \
     --sql="WITH live AS (SELECT workspace_id, lease_id FROM tr_lease@{FORCE_INDEX=tr_lease_by_state} WHERE state IN ('open', 'draining')), won AS (SELECT p.workspace_id, p.lease_id, JSON_VALUE(w, '$.a') AS authorization_id FROM live l JOIN tr_lease_winners p ON p.workspace_id = l.workspace_id AND p.lease_id = l.lease_id CROSS JOIN UNNEST(JSON_QUERY_ARRAY(SAFE_CONVERT_BYTES_TO_STRING(p.pack), '$.winners')) AS w), drained AS (SELECT DISTINCT d.workspace_id, d.lease_id, d.authorization_id FROM live l JOIN tr_lease_drain d ON d.workspace_id = l.workspace_id AND d.lease_id = l.lease_id WHERE d.commit_ts < TIMESTAMP '2026-12-21T12:00:00Z') SELECT 'undecided' AS what, d.workspace_id, d.lease_id, d.authorization_id, CAST(NULL AS INT64) AS commit_version FROM drained d LEFT JOIN@{JOIN_METHOD=HASH_JOIN} won w ON w.workspace_id = d.workspace_id AND w.lease_id = d.lease_id AND w.authorization_id = d.authorization_id WHERE w.authorization_id IS NULL UNION ALL SELECT 'waiting' AS what, workspace_id, lease_id, CAST(NULL AS STRING) AS authorization_id, commit_version FROM tr_lease_winners@{FORCE_INDEX=tr_lease_winners_by_work} WHERE work_done_at IS NULL" \
     > closeoff-1.json \
     && python3 scripts/fastpath/close_off.py waiting closeoff-1.json closeoff-1.json
   ```

   It seeks the leases that are open or draining by `tr_lease_by_state`, each
   one's rows in `tr_lease_drain` and its packs by the lease's key, and the
   packs that wait by `tr_lease_winners_by_work`: some tens of leases and a few
   thousand packs. Its rows name workspaces and authorizations, so the file
   stays on the machine and only the counts are written anywhere.

   No row says `undecided`: a row of a lease's drain log from before E whose
   authorization is in none of that lease's packs. While one does, the day or
   size is not closed off, and the read is made again later. A closed lease has
   none, since its close refuses while there is one.

   The rows that say `waiting` are packs whose work is not done. The command
   counts both kinds, and names no row. Given the one file twice it passes
   only when that read has no row of either kind: then R is when that read
   returned. Otherwise make the read again five minutes later, into the next
   file, and again. A read with an `undecided` row is no first list: a row
   that is in no pack yet is in none of its list's, so nothing later could be
   held to it. The first list is the first read that was whole and had no
   `undecided` row, and the reads go on until the command, given that file and
   the last, exits 0: neither has an `undecided` row, and no pack of the first
   list is in the last (`fastpath-key-rotation.md` has the same rule; one that
   stays pages as `pending_work_overdue`). R is when the last of these reads
   returned. No file is written over: the first list is what every later one is
   held to.
3. **Every window that counts is whole.** The windows that count are those
   from the one S is in to the one R is in. The comparer reads a window ten
   minutes after it ends, so some twenty minutes after R, take its lines of
   the whole time and read them:

   ```bash
   gcloud logging read 'logName="projects/quill-cloud-proxy/logs/fastpath_journal"
     AND jsonPayload.MESSAGE:"fastpath record compare: window_start="
     AND timestamp>="2026-12-20T12:00:00Z"' \
     --project=quill-cloud-proxy --limit=5000 \
     --format='value(timestamp,jsonPayload.MESSAGE)' > windows.txt \
     && lines=$(wc -l < windows.txt) && test "$lines" -lt 5000 \
     && python3 scripts/fastpath/close_off.py windows --from 2026-12-20T12:00:00Z \
     --through 2026-12-21T12:31:00Z --day-end 2026-12-21T12:00:00Z windows.txt
   ```

   with S, R and E in place of the times of `--from` (and of the read),
   `--through` and `--day-end`. The reader runs only if the read exited 0 and
   gave fewer lines than its limit. The read gives the newest lines first, so
   one that its limit cut off has lost the oldest, and with them an earlier
   line of a window, which can say what a later one no longer does: read again
   with a higher `--limit`, and the same number in the `test`. A day's S and E
   are the starts of windows, 24
   hours apart, and the command refuses others: a day that began within a
   window would be given all of it. For a size, `--of` goes in place of
   `--day-end`, with the N of "A size has its numbers":

   ```bash
   python3 scripts/fastpath/close_off.py windows --from 2026-12-21T00:10:00Z \
     --through 2026-12-21T12:31:00Z --of 1000 windows.txt
   ```

   Each window counts once: its part of `late` by the line that shows the most,
   as 3 says, and everything else by the last of its lines that say
   `complete=true`; what is wrong is summed over them all, and what there is of
   a day, the settles compared and those timed, over the windows before E
   alone. It exits 0, or says what does not hold: a window with no complete
   line, a sum of `differing`, `record_missing`, `row_missing`, `untimed` or
   `over_2m` that is not 0, one of the first three that is not 0 in any line of
   a window, which is to explain though a later line has it no more, more late
   than a hundredth allows, a day with fewer than a thousand compared, and a
   size with fewer compared than N and the hundredth's ten. It refuses a line
   that is not whole or whose counts cannot be, and two lines of one window and
   one time that differ.

   A gate's day has one number more, which the command does not read. Once
   the comparison has run a day, the day's `in_day.compared` is at least half
   the mean of that number over the days that it has run before, up to seven
   of them (section 8.1): each day's answer is kept for that. A comparison's
   first day has the thousand alone.

   `python_short` is how many records Python sent short (`short` less
   `short_load`), which must be none but for one that was too large. Each has a
   `fastpath record compare short:` line of a window that counts, whose
   `authorization_id` is in a service's `fastpath full record too large, sent
   short`. Neither is searched for by the windows' own times. The comparer
   writes its line as it reads the window, ten minutes after the window ends,
   and later still when it reads it again: its lines are taken from S to the
   time of the read above, with no earlier end, and of them those whose
   `window_start` is of a window that counts. A service writes its line as
   the settle is sent, which can be before the window in which its winner's
   work was done, and before S: its lines are taken from a day before S. A
   line that a search does not reach leaves its record named by nobody, so a
   search that is too narrow fails the day and never passes it. Each search
   has its `timestamp>=` in the filter and a `--limit` above what it returns,
   and not the `--freshness` and the limits of the commands in "Turning the
   full record on", step 5, which are for a look at the last day:
   `--too-large` takes how many were so named, and the command fails while
   `python_short` is more. The settle drain's worker writes no
   such line (its log keeps a warning's logger and level alone), so a short
   record that only it sent is named by nobody and cannot be allowed: the day
   or the size does not count. One `not made, sent short` is a fault in the
   service.
4. **The winners were checked.** A pass of the fleet audit that began after the
   last of those windows ended has `complete=true` and `faults=0`
   (`fastpath-alerts.md`, "The fleet audit"), and `fastpathctl audit` has
   passed for any workspace that was turned off too long before that pass to
   be in it (26 hours).

A day that counts has more to it (section 8.1): nothing that pages did, which is
the list below, and every count was reported for every ten minutes.

**Each size has its own day.** The tenth is closed off with its four numbers
and its day counted before all is marked, and all has the next day at the
earliest. The design's shared day of a first workspace and a tenth does not
arise, since this step has no size of one workspace.

**While any row is marked**, all of these hold, and a day with one that does not
is not a day that counts:

- `settle_quarantined`, `pending_work_overdue`, `record_compare_diff`,
  `record_compare_late` and the follow-ups' two alerts have not fired
  (`fastpath-alerts.md`).
- The number of open marked rows goes down as well as up. It is read by its
  index, and is small (those in flight, the few that the auditor has not
  reached, and those that wait for a record or for a person,
  `pending_work_overdue` and `settle_quarantined`):

  ```bash
  gcloud spanner databases execute-sql trusted-router --instance=trusted-router-nam6 \
    --project=quill-cloud-proxy --priority=low --timeout=10s \
    --sql="SELECT COUNT(*) AS open_marked FROM tr_gateway_authorization@{FORCE_INDEX=tr_gateway_authorization_by_mark} WHERE lease_mark = 'settle' AND settled = FALSE"
  ```

### Stopping, and going back

To stop, set `TR_FASTPATH_SETTLE_MARK_WORKSPACES` and
`TR_FASTPATH_HEARTBEAT_MARK_WORKSPACES` to `""`, and
`TR_FASTPATH_SETTLE_MARK_PERCENT`, `TR_FASTPATH_HEARTBEAT_MARK_PERCENT`,
`TR_FASTPATH_MESSAGES_PERCENT` and `TR_FASTPATH_NOT_STREAMING_PERCENT` to `"0"`, in
`scripts/deploy/fastpath_lists.sh`. In the same change
`TR_ASYNC_SETTLE_IMAGE_INPUT` goes to `false`,
`TR_FASTPATH_EDGE_SETTLE_NOT_STREAMING` goes to `false`, and
`TR_FASTPATH_EDGE_SETTLE_MESSAGES` goes to `false`, in
`scripts/deploy/rollout.sh` (the last two where `tests/test_fastpath_lists.py` has them
too), whichever of the three is `true` there. Then deploy every region: a router does
not start with a heartbeat's mark, or with step 17's ("Requests that do not
stream"), where settles have none, but it does start with step 17's answers and image
tickets on. The answers are for marked requests alone. The tickets are not: a
request with an image could go on getting one, and without a mark its settle costs
Python more commits than it does without a ticket. New requests are
Python's again two minutes after the last of them. Nothing else moves: what is
marked stays marked, and its auditor writes it. This is enough for a fault in the
new path, and it is all that is done in a hurry.

**Neither setting below goes off, and the nodes' unit does not go back, while a
marked row is open or could still be inserted.** A router without the setting
answers a marked row's settle as it does any other's, from an intent that a
crash loses, and an auditor whose unit lacks `-write-settles` writes no marked
settle. No node's release goes back at all (7). So, only if one has to go back,
and in this order:

1. Stop, as above, and let T be two minutes after the last region's deploy.
2. An hour after T, run the census with that T until it exits 0 with `-yes`
   ("Running the lease census"). Its floors refuse an insert that a paused
   process could still make. No ticket of a marked row is left by then either.
   Where it goes on exiting 3 for a row that does not finish, the row may be a
   marked one whose settle the auditor kept: an entry of `tr_lease_quarantine`
   whose authorization is open and marked is not written by Python, and
   nothing says that an auditor will come to it again (`fastpath-alerts.md`,
   "Mending a kept settle"), so the census can say the same until it is
   mended. Read the table by the read of 7. Each entry whose authorization is
   open and marked is mended by a change of its own (`fastpath-alerts.md`,
   "Mending a kept settle"), and going back waits for that: this text has no
   rules for a mend. Then run the whole guarded census again with the same
   T. An entry that is gone does not say that its settle is written. The two
   reads of the table in 7 are made all the same.
3. Wait until no marked row is open (the count above is 0). That count is of
   authorizations, and it is not the quarantine's. A settle that the auditor
   kept in `tr_lease_quarantine` holds the count above 0 only while its
   authorization is open and marked: mend that one first (`fastpath-alerts.md`,
   `settle_quarantined`). An entry's reason is of the read that kept it, and
   the count is of the rows as they are now. Whether an entry's authorization
   is in the count is read of the authorization, by its key, and not of the
   entry's reason. The close-off of 7
   passes with entries there: 7 reads the table itself. 4's count is of
   follow-ups and has nothing of the table either: a follow-up that was
   written with the rows of a settle kept as `usage_unbooked` waits in 4's
   count as any settle's does, whatever becomes of the entry, and what it
   asks can be replaced by a later settle's asking before it is made. No
   follow-up of its key's windows was written, since its usage was not booked
   on the key: those are for the change that books it.
4. Wait until no follow-up waits:

   ```bash
   gcloud spanner databases execute-sql trusted-router --instance=trusted-router-nam6 \
     --project=quill-cloud-proxy --priority=low --timeout=10s \
     --sql="SELECT COUNT(*) AS waiting FROM tr_settle_followup@{FORCE_INDEX=tr_settle_followup_by_due} WHERE due_shard BETWEEN 0 AND 15 AND due_at IS NOT NULL"
   ```

5. A router does not start with `TR_FASTPATH_EDGE_SETTLES`,
   `TR_FASTPATH_MARKED_HEARTBEATS` or `TR_FASTPATH_EDGE_HEARTBEATS` on and
   `TR_FASTPATH_MARKED_SETTLES` off, so each of the three goes off first, by the
   way back of its own section. Nor does it start with `TR_FASTPATH_EDGE_SETTLES`
   off and `TR_FASTPATH_EDGE_SETTLE_PERCENT` other than `0`, or a workspace in
   `TR_FASTPATH_EDGE_SETTLE_WORKSPACES`, or with
   `TR_FASTPATH_EDGE_SETTLE_NOT_STREAMING` or `TR_FASTPATH_EDGE_SETTLE_MESSAGES` on: step 11 is stopped before that ("To stop"
   in "Answering settles"), as step 14 is before the third goes off
   (`TR_FASTPATH_EDGE_HEARTBEAT_PERCENT`, `TR_FASTPATH_EDGE_HEARTBEAT_WORKSPACES`;
   "To stop" in "Answering heartbeats"). Then set `TR_FASTPATH_MARKED_SETTLES` to false
   in `scripts/deploy/rollout.sh`, and in the two tests that hold it there
   (`test_the_deployed_marks_are_ones_the_settings_start_with` in
   `tests/test_fastpath_lists.py` and
   `test_the_worker_has_all_three_on_as_the_routers_have_them_for_a_mark` in
   `tests/test_settle_drain_deploy.py`), deploy every region and then the settle
   drain, and check by the loop of step 3 above that no revision with it on
   serves. The fleet's tests (`tests/test_fastpath_marked_settles_fleet.py`)
   ask what they ask only while the setting is on, so this change and 7's
   leave them as they are, and turning the setting on again asks it all
   again. Keep the loop's lines in `serving.txt` and write down when the last
   deploy ended: the gate below reads both. `TR_FASTPATH_SETTLE_FOLLOWUPS` may
   go off with it, in the same places. The public service took that setting
   from the routers' revision when it was deployed
   (`scripts/deploy/public_surface.sh`), and goes on listing the drain's
   heartbeat until it is deployed again, which the same workflow does after the
   routers. If the follow-ups went off too, then once that deploy has ended
   `https://trustedrouter.com/fleet.json` has no `scheduler:settle-followups`
   row:

   ```bash
   curl -sS --fail https://trustedrouter.com/fleet.json \
     | python3 -c 'import json,sys; body=json.load(sys.stdin); beats=body["data"].get("heartbeats") if isinstance(body, dict) and isinstance(body.get("data"), dict) else None; sys.exit("no list of heartbeats") if not (isinstance(beats, list) and beats) else sys.exit("bad heartbeat row") if not all(isinstance(b, dict) and isinstance(b.get("name"), str) and b["name"] for b in beats) else sys.exit("the row is still there") if any(b["name"] == "scheduler:settle-followups" for b in beats) else print("gone, of", len(beats))'
   ```

   It prints `gone, of` and how many heartbeats there are, and exits 0, only
   for an answer with a non-empty list of heartbeats and no such row in it:
   otherwise it exits nonzero with a message on standard error and writes
   nothing to standard output. A row that
   stays is a public revision from before, and
   would turn stale with nothing wrong. If the follow-ups stay on, the row
   stays, with a `last_beat_at` of the last ten minutes, as before.
   The settlement status reads stay as they are: a settled marked row has no
   intent, and a router from before them would call it not found.
6. **Gate: no instance with the setting on is left.** The loop reads where
   requests go. A revision that gets none can still have an instance that
   finishes what it began, and the settle drain's works without requests.
   While a router has the setting on, every node writes settles: the fleet's
   tests hold that of the repository, and this gate holds it of what runs,
   before 7 takes the flag from the nodes. So, for each service and region,
   the only revision with an
   instance in ten minutes that began after the last deploy ended is the one
   that the loop printed. The metric is some minutes behind, so the ten minutes
   end five minutes ago or more:

   ```bash
   DEPLOYED=2026-12-21T12:00:00Z
   times=$(python3 -c 'import datetime as d; now = d.datetime.now(d.timezone.utc); print(*((now - d.timedelta(minutes=m)).strftime("%Y-%m-%dT%H:%M:%SZ") for m in (15, 5)))') \
     && read -r START END <<< "$times" \
     && token=$(gcloud auth print-access-token) \
     && curl -fsS -G -H "Authorization: Bearer $token" \
     https://monitoring.googleapis.com/v3/projects/quill-cloud-proxy/timeSeries \
     --data-urlencode 'filter=metric.type="run.googleapis.com/container/instance_count" AND resource.labels.service_name=one_of("trusted-router","trusted-router-settle-drain")' \
     --data-urlencode "interval.startTime=$START" \
     --data-urlencode "interval.endTime=$END" \
     --data-urlencode 'aggregation.alignmentPeriod=60s' \
     --data-urlencode 'aggregation.perSeriesAligner=ALIGN_MAX' \
     --data-urlencode 'aggregation.crossSeriesReducer=REDUCE_SUM' \
     --data-urlencode 'aggregation.groupByFields=resource.labels.service_name' \
     --data-urlencode 'aggregation.groupByFields=resource.labels.location' \
     --data-urlencode 'aggregation.groupByFields=resource.labels.revision_name' \
     > instances.json \
     && python3 scripts/fastpath/instances_left.py --serving serving.txt --after "$DEPLOYED" --start "$START" --end "$END" < instances.json
   ```

   with the time that the last deploy ended in place of the one here. The two
   ends are of one reading of the clock, ten minutes apart. The answer has a
   count for each minute. The command refuses an answer in which some minute of
   the ten has no count of a revision that serves (it is an answer to another
   question), as well as a shorter time, an answer of another metric, and a
   point outside the ten minutes. It exits 0 and lists nothing `left`. An
   instance of a revision before is named, and so is one of a service or region
   that the loop printed no line for: wait, and read again. An answer that is
   not whole (another page, an error of the query's, a place that it could not
   reach, a point without a count) is refused, and shows nothing: an instance
   that it left out is not one that is gone.

   Then run the loop of step 3 once more, into `serving-after.txt`, and
   compare: `cmp serving.txt serving-after.txt` says nothing, and every line
   still prints `['false']` for `TR_FASTPATH_MARKED_SETTLES`. A deploy that
   went by while the gate was read serves another revision than the one the
   gate was held to: the gate is made again from 5's check, with the new
   lines.
7. Only then, and no sooner than R, do nodes whose unit has no
   `-write-settles` take over, on the release that the nodes run or a later
   one ("A flag the unit passes" has the order, which is the same in both
   directions). R is of the time at which the count of 3 first read 0, closed
   off as a day's end is: steps 1 and 2 of "Closing off a day, or a size" with
   that time as E, until the command of step 2, given the first list and the
   last read, exits 0. R is when that last read returned. A pack with a
   marked settle can wait for another winner's record after its own row was
   written, and its work is an auditor's that writes settles. The count of 3
   does not see that, and `pending_work_overdue` says it of a pack once an
   hour at most from each auditor that sees it, so an hour without it does
   not show that the pack is done. R does: every pack that waited when the
   count read 0 had its work done by R, and no marked settle is written after
   that, so from R on no pack is left for an auditor that writes none. The
   tests that hold the unit's flags change with the unit. The unit goes back
   and the binary does not: the nodes are made anew from the startup script
   without the flag, with the pin as it is.

   What the table holds is written down before the nodes change. After R,
   read `tr_lease_quarantine` whole, a page at a time by its key, with `""`
   for AFTER and then the last id of the page before, until a page has fewer
   than a hundred rows:

   ```bash
   AFTER=""
   gcloud spanner databases execute-sql trusted-router --instance=trusted-router-nam6 \
     --project=quill-cloud-proxy --priority=low --timeout=10s \
     --sql="SELECT authorization_id, reason, quarantined_at FROM tr_lease_quarantine WHERE authorization_id > '$AFTER' ORDER BY authorization_id LIMIT 100"
   ```

   The table holds nothing while all is well. What it holds at this read is
   not every settle that was ever kept: an entry can have gone since with no
   mend (`fastpath-alerts.md`, "Mending a kept settle"), and of those only
   their alerts can tell, which not every entry has (`fastpath-alerts.md`,
   `settle_quarantined`). Whether a
   marked row is still open is for the count of 3 to say, and not for this
   read. Each entry that is there is taken as its `settle_quarantined` says
   (`fastpath-alerts.md`), one at a time, and written down with its reason and
   what was done, before a node without the flag is made: such a node knows
   nothing of the table, so nothing tells of an entry again, and none goes or
   changes by itself. An entry that is written down so can stay in the table,
   as one that says `usage_unbooked` does whatever was booked since; one that
   is not written down cannot. A node with the flag can write an entry, or
   change one, for as long as it runs, also after this read has passed the
   entry's key. So the table is read the same way once more, ten minutes
   after the last node with the flag is off, and has no entry then that is
   not written down as it is then.

   No node and no load generator is given a release from before the mark by
   this runbook, at any time after the first mark. Such a release opens no
   envelope that has an admission (`fastpath/internal/frontdoor/envelope.go`),
   and Python puts one into the envelope of every hold of a workspace whose
   settles are marked, of its unmarked rows too. Those envelopes are named
   long after their rows are settled. A refill that waits for its booking in
   `tr_settle_outbox` asks `/v1/disposition` with its row's envelope each
   time it is tried, for as long as it waits, and an older front door would
   refuse it each time, so that it went on waiting. An older
   comparer would read a marked row's envelope as broken: a
   `fastpath_envelope` difference, and `record_compare_diff` for a settle
   that was right. None of the counts above reads `tr_settle_outbox`, and
   none needs to, while every node opens what Python sealed. Going further
   back is not a step of this text: it is a change of its own, reviewed as
   one, that first shows that nothing names such an envelope.

   A node made while the repository's unit does not pass `-write-settles` is
   never added to `WRITING_NODES` in
   `tests/test_fastpath_marked_settles_fleet.py`. Because Terraform keeps the
   startup script each node was made with (`ignore_changes`), turning
   `TR_FASTPATH_MARKED_SETTLES` on again then fails that test until every such
   node is replaced by one made while the unit passes the flag, whose name is
   added to `WRITING_NODES` in the same change.

A router does not go back past the release that brought the marked settle while any
marked row is left, open or settled: an older one writes a row without its mark,
also that of a hold which ended at nothing long ago and whose settle comes now, and
then nobody reads it. The last is deleted some 30 days after it ended. The lists and the
setting are the way back; the code goes forward.

## Answering settles

Step 11 of `docs/design/fast-admission-terminals.md` (sections 5.1 and 8): for
the workspaces that the edge policy names, the edge answers a marked `async-v1`
settle once the lease's owner has given it the win, and Python never sees it.
Whose settles those are is `TR_FASTPATH_EDGE_SETTLE_WORKSPACES` and
`TR_FASTPATH_EDGE_SETTLE_PERCENT`, in `scripts/deploy/rollout.sh` beside
`TR_FASTPATH_EDGE_SETTLES`.

A settle that the edge asks about and gets no win for (`asked.<reason>`) goes
on to Python, which answers it, as it does every settle that the edge passes.
One settle in a hundred of those that the edge would answer is Python's at every
size, and is compared as in step 10; so is every settle of a workspace that the
edge does not answer yet.

**Before the first size**, all of these hold:

1. The corpus, the calendar and the faults have passed on the releases that run
   (section 8.1 of the design), and each shape signature that production
   counted, in the seven days before or in thirty once that many exist, has its
   case. A signature or a heartbeat verdict that has none blocks the size until
   it has one.
2. Step 8's last size, every workspace, is closed off, and its day has counted
   ("Marking settles").
3. The three conditions at the end of "Raising the settle route weight", step 5
   ("Go on to step 11 ..."), of a window of step 10, or a counted day, that began
   after 1 had passed and after 2's size had begun, on the releases that still
   run. One that counted while a tenth was marked, or on an earlier release, is
   not the one. A shape first seen since it began, which 1 then asks a case for,
   does not begin it again if the case passes on those releases with no change of
   their code; nor does a release that changes nothing on the path compared, or a
   node replaced (section 8.1 of the design). The route is still at weight `100`.
4. No router is read-only: such a router publishes a policy that names nobody,
   and the edge would answer in turns with whichever policy came last.

   ```bash
   (set -o pipefail
   for region in us-central1 us-east4 europe-west4 southamerica-east1; do
     rev=$(gcloud run services describe trusted-router --region="$region" --project=quill-cloud-proxy \
       --format=json | python3 scripts/deploy/resolve_active_revision.py) || exit 1
     said=$(gcloud run revisions describe "$rev" --region="$region" --project=quill-cloud-proxy \
       --format=json | python3 -c 'import json,sys; env=json.load(sys.stdin)["spec"]["containers"][0]["env"]; print([[v.get("value", v.get("valueFrom")) for v in env if v["name"].upper() == n] for n in ("TR_READ_ONLY", "TR_FASTPATH_EDGE_SETTLES", "TR_FASTPATH_EDGE_SETTLE_WORKSPACES", "TR_FASTPATH_EDGE_SETTLE_PERCENT")])') || exit 1
     echo "$region $rev $said"
   done) || exit 1
   ```

   It exits 0, and each of the four regions prints `[[], ['true'], [], []]`.
   After a size's deploy, the last is the size's percent, as `['10']`, and the
   others are as they were. A setting that is read from a secret shows the
   secret's name, and one that is there twice, in capitals or not, shows both:
   either is to be taken out first.

**Then the sizes**: a tenth (`10`), and then all (`100`), with a half (`50`)
between them when the tenth has too few ("A tenth with too few", below), each by
a change of `TR_FASTPATH_EDGE_SETTLE_PERCENT` in `scripts/deploy/rollout.sh`, and
of the test that holds it (`tests/test_fastpath_lists.py`), and its deploy to every
region. No size is one workspace by name, since this file and that one are
public. Each has a window of its own, four hours or more of the standing
comparison (section 8.1 of the design), and no size begins before the window of the
one before it is closed off.

**A size starts at S.** Every node has logged `fastpath edge policy: poll
status=200 outcome=installed` with an `issued_at` later than the end of the last
region's deploy: S is the first tenth minute (the start of one of the comparer's
windows) two minutes or more after the last of those lines, and is written down
before anything is read. A deploy that failed or was made again has another S,
after it. One that ended on the way, or left a region held, leaves routers with
two percents, and a node goes by whichever policy came last. Each settle still
gets the one win that its lease has, from the edge or from Python, but no size
has begun, and every region is brought to one percent before one does ("A deploy
that ended on the way", below). E is a tenth minute four hours or more after
S, and is written down before anything is read for it. A window whose numbers in
2 below are too low gets a later E, and everything is read again for that one.

**A tenth with too few.** It is a tenth of the workspaces, of which a dozen or so
run on leases, so it can be one of them, and a thousand would take days. A tenth
that has had a day or more is then read with `--size --tenth` in 2 below. That asks
for a hundred that the edge answered and for none of the hundredth, and for all else
as of any size. The next size is a half, and not all, and is read without `--tenth`.

**While a size runs**, look at it each hour, and stop (below) at once when any of
these is so:

- a `fastpath.settle_differs` line, which pages (`fastpath-alerts.md`). It
  blocks the next size, and the size's window begins again, with a new S, once
  its cause is mended on every node and router;
- a page of a policy whose name begins `TR Fast path`, or of `TR Gateway:
  settle unavailable surge`, `TR Gateway: billing path 5xx` or `TR Gateway:
  settle 503 not marked retryable`;
- a page that section 4.6 of the design names, or `settle_quarantined`;
- a node that is not `HEALTHY` in `tr-fastpath-edge-backend` when nobody is
  replacing it.

**A size is closed off** a quarter of an hour or more after E:

1. Take `settles.log`, `passes.log`, `nodes.txt` and `served.txt` by the reads of
   "Raising the settle route weight", step 5, with this window's times, and hold
   each to its limit as there.

2. Read them as a size:

   ```bash
   python3 scripts/fastpath/comparison_day.py --of settle --size \
     --start 2026-12-26T14:00:00Z --end 2026-12-26T18:00:00Z \
     --served served.txt --passes passes.log --apart apart.txt settles.log
   ```

   with S and E in place of the times. It exits 0 only if every settle that
   arrived has its end and every node reported, as in step 10; none differs,
   failed (but for `failed.no_snapshot` just after the end of its node's snapshot,
   as in step 10) or hit `passed.no_rules`; the edge
   answered a thousand or more (`served`); and ten or more of the hundredth were
   compared (`held_back_compared`). `passed.no_rules` is a settle that came while
   the node had no policy, or one with no rules for settles, and Python answered
   it. A router's process that could not read its ticket key as it started
   publishes such a policy for as long as it lives: a deploy of every region ends
   it, and the window begins again with a new S. A process whose totals stop
   without `last=1` is explained as in step 10. One whose passes and totals do not
   go on together fails the window, whatever is known of how it ended.
3. In what it printed, the `asked.<reason>` ends together are no more than one
   in a hundred of `answered`. More is no wrong answer, since Python gave each
   of those its own, but the edge is not doing what the step is for: find out
   why before the next size.
4. The window's records are closed off as step 8's are, by all four numbered
   steps of "Closing off a day, or a size", with this S and E and, in the third,
   `--size-end` with E in place of `--day-end`. That holds what the edge's settles booked to what they were charged,
   and to section 4.6's bound: 99 of a hundred records written in 30 seconds.
5. `tr_lease_quarantine` is read whole again, as 3 above had it read before the
   first size, and has no entry but those whose cause is mended and written
   down.

**A deploy that ended on the way** can leave a region's traffic on two
revisions, or the tag `staged-drain` on the one that it was leaving. The next
deploy, whatever it sets, refuses to start while a region that is not held has
either of these: two revisions with traffic, or the tag on one that has none. If
the edge has to answer none, the settle route goes to weight `0`
first, which needs no deploy ("The way back" of "Raising the settle route
weight"). Then, with the deploy lock still held by the run that ended:

1. See that the run is over and that nothing it started still goes on
   ("Recovery" of `docs/design/two-cloud-rollouts.md`).
2. In each region read the traffic and the tag:

   ```bash
   gcloud run services describe trusted-router --region=REGION --project=quill-cloud-proxy --format='yaml(status.traffic)'
   ```

   Where two revisions have traffic, all of it goes back to the one that served
   before. That is the second of the two that the ended run's last line of the form
   `[staged-traffic REGION] shifting traffic: N% NEW / M% OLD` names. At the first
   two stages nothing else tells, since the tag comes with the last. The two have to
   be those that have the traffic now, and the tag, where it is, has to be on the
   second: if either is not so, find out why before anything is moved. A held region
   is not the run's, and stays as it is.

   ```bash
   gcloud run services update-traffic trusted-router --region=REGION --project=quill-cloud-proxy --to-revisions=REVISION=100
   ```

3. Where the tag is, and only once the traffic is whole, it is taken off by the
   rule of `docs/incidents/2026-10-22-retired-billing-revision.md`, "Verification
   and recovery": at once if the revision with the tag has all the traffic, and
   if the new one has it, after fifteen healthy minutes more.

   ```bash
   gcloud run services update-traffic trusted-router --region=REGION --project=quill-cloud-proxy --remove-tags=staged-drain
   ```

4. Recover the lock, as the same "Recovery" says.
5. A held region was not moved, and no deploy moves it. Lift the hold once what it
   was for is over ("Holding regional traffic during an incident" of
   `docs/runbook.md`), and deploy again, this size or the stop.

**To stop**, one change gives `ENV_VARS` in `scripts/deploy/rollout.sh` these three
values, and `tests/test_fastpath_lists.py` the same, since CI refuses the one without
the other:

```text
  "TR_FASTPATH_EDGE_SETTLE_PERCENT=0"
  "TR_FASTPATH_EDGE_SETTLE_NOT_STREAMING=false"
  "TR_FASTPATH_EDGE_SETTLE_MESSAGES=false"
```

The second has that value already unless step 17's answers are on ("Requests that do
not stream"), and the third unless step 15's are ("Claude-style requests
(/v1/messages)"). A router does not start with either of them on and the percent below
`100`, so the three are never more than one deploy. Deploy every region, until the look at the routers
above prints `[[], ['true'], [], ['0']]` of each: a list of workspaces, the third,
would go on being answered. A deploy
whose billing gate rolls it back, since the edge itself answers with a 5xx, is no
stop: then the route goes to weight `0` first ("The way back" of "Raising the
settle route weight", step 1). A stop is
never the size before: the workspaces of that one would still be answered by
the edge. Python answers every settle that arrives once every node has installed a
policy from after the last region's deploy, as for S, or, for a node that does
not say so, two minutes after that deploy, when the policy that it holds has
expired. Nothing else moves: what the edge answered is won in the lease, its
auditor writes it, and a retry of it gets the same win from Python. That is all
that is done in a hurry. The route goes back to weight `0` only for a fault
that passing a settle on would have too, and a node goes back to an older
release only after this stop, by "The way back" of "Raising the settle route
weight" and, while `TR_FASTPATH_EDGE_HEARTBEATS` is on, step 5 of "Raising the
heartbeat route weight", which have what must hold before it. Step 17 has release
floors of its own, for routers, nodes and the settle drain: "The releases do not go
back" in "Requests that do not stream", which may ask for a stop of its own first.

## Turning the fleet audit on

The fleet audit (`docs/design/fast-admission-widening.md` §7,
`fastpath-alerts.md`, "The fleet audit") runs on a node started with
`-fleet-audit`, which the startup script passes when the instance attribute
`fastpath-fleet-audit` is `true`. One literal, `local.fastpath_fleet_audit`
in `infra/fastpath.tf`, sets the attribute on every us-central1 node and enables the
policy on the audit's lines' absence, so the two move together.

Who owns the ring key `fleet-audit` ignores the flag: the ring picks the
owner among every live, serving member with the owner role, whether or not
it runs with `-fleet-audit`. A node that owns the key without the flag
audits nothing, and the absence policy cannot see it: a metric-absence
condition fires only on a series that has reported before, and an audit
that never started never reported. So the literal set `true` proves nothing
by itself; the gate below is what does. In order:

1. Pin a release whose command takes `-fleet-audit` ("A flag the unit
   passes"; `tests/test_fastpath_fleet_audit.py` refuses the literal `true`
   under a pin that does not).
2. Bring the startup script that reads the attribute to each of them, through
   nodes added under new names, as for the decide attribute: a node keeps
   the script it was created with.
3. Set the literal `true` and apply. A node takes the flag only when its
   unit is written again, one node at a time, the other serving, exactly as
   "Turning the edge policy and the decide shadow on" takes a metadata
   change: mark it leaving, wait for its leases and the balancer, stop the
   unit, run `sudo google_metadata_script_runner startup`, and read the
   running command line from the process (`-fleet-audit` in it). A reset is
   not enough.
4. **Gate: every node rewritten, then a line from the owner.** The step is
   not done until each of these nodes' running command line carries `-fleet-audit`
   and a line of the audit has been seen from the node that owns the key,
   within a minute or two of the last rewrite (a new owner begins within a
   minute; its first line is written as its pass begins):

   ```bash
   gcloud logging read 'logName="projects/quill-cloud-proxy/logs/fastpath_journal" AND jsonPayload.MESSAGE:"fastpath fleet audit: due="' \
     --project=quill-cloud-proxy --freshness=30m --limit=10 \
     --format='table(timestamp,labels."compute.googleapis.com/resource_name",jsonPayload.MESSAGE)'
   ```

   No line means the owner runs without the flag, or its start failed:
   check every node's command line again before going on. Only once a line
   is seen does the absence policy watch anything.
5. Read the summaries (`ended=true`, `fastpath-alerts.md`); once one with
   `complete=true` covers the pilot set, stop
   `/var/tmp/pilot-audit-hourly.sh` (`docs/design/fast-admission-pilot.md`).

Turning it off is the literal `false` and the same unit rewrite; the
absence policy is disabled by the same apply.

## The settle log's hedge

An owner sends a settle log batch whose Publish call is unanswered after
`-settle-hedge` (the release's default 250ms) again beside it, at most
three more times, each within the publish deadline, so a call the server
holds does not hold the lease's key for the whole 5 s (2026-11-16, #2671).
It never hedges a batch past 64 KiB, and hedges stay within about a tenth
of calls beyond a burst of a hundred. A node runs the burst of a hundred,
and logs `hedges_withheld_size`, only once it runs a release with that
change; a release before it has a burst of ten and no such field ("Taking a
pinned release", and `infra/fastpath.tf` for what is pinned). On 2026-12-11
one owner node's settle log records waited seconds to be acknowledged while
the other node's did not. The minute line measures that wait from hand-over,
queueing and republishing included, not each call. The hedges that node sent
nearly all won, and nearly every publish failure of the week before came in
a minute in which a hedge was withheld. Minute totals cannot show the order
within a minute, but they fit a bank of ten spent early in a stall, leaving
later held batches with no further copy; the busiest minute asked for about
ten times what that bank held. The owner's minute line counts it:
`publish_calls` (batches sent), `publish_hedges`, `hedges_won` (batches a
hedge acknowledged), `hedges_withheld` (by size or budget, a batch's first
hedge or a later one) and `hedges_withheld_size` (of those, by size). None
of these alone says the settle log is slow throughout: hedges
past a tenth of `publish_calls` can be a short stall spending banked
hedges, and `hedges_won=0` with hedges sent can be first calls that answered
before their hedges did. Read them beside `publish_failures`, `ack_max_ms`
and the topic's `send_request_count` by response code. Hedge losers can
appear there as `cancelled`; a loser that had already answered or failed
does not, and the topic does not say which requests were hedges.

Turning it off:

1. **A node created from the script that reads `fastpath-settle-hedge`**
   (check: `gcloud compute instances describe NODE --zone=ZONE
   --project=quill-cloud-proxy --format='value(metadata.items.startup-script)'
   | grep -c settle-hedge` is not 0): in `infra/fastpath.tf` set

   ```hcl
   fastpath_settle_hedge = "0"
   ```

   and apply (metadata, in place), then take each node by the unit
   rewrite, one at a time, the other serving, exactly
   as "Turning the edge policy and the decide shadow on" takes a metadata
   change: mark it leaving, wait for its leases and the balancer, stop the
   unit, run `sudo google_metadata_script_runner startup`, and read
   `-settle-hedge 0` back from the running process. A reset is not enough.
2. **Back to a bank of ten, hedges still on:** pin the release before the
   bank of a hundred (`ffb606338`, or any later release without it) and take
   it as "Taking a pinned release" says. Not a release from before #2671:
   today's nodes pass `-edge-decide-cache-wait`, which those releases do not
   take, so their unit would not start ("A flag the unit passes"). Once the
   release that writes `lease_id` has run on any node, never pin `ffb606338`
   or any release below the retirement guard release (`6cca24c2e`):
   `ffb606338` lacks the retirement guards ("Taking a pinned release"), so
   use `fastpath_settle_hedge = "0"` above instead of pinning below
   `6cca24c2e`.

The script refuses any value but `0` or `1ms` to `9999ms` before writing the
unit. The attribute is set only with a pinned release that takes
`-settle-hedge` ("A flag the unit passes"); `""` leaves it off.

## Starved leases

A shard is starved when a request finds no room under any lease that still
admits, just after the store refused the shard a top-up for the floor or the
allowance, that refusal read a headroom outside leases under the
request's hold, and what the leases hold beyond what they consumed would
make up the difference. The
money it needs is split between a lease
too small for it and the headroom outside leases, so the synchronous path
answers it the
lease-headroom 503 (`billing.lease_headroom_unavailable`), and every retry
meets the same answer until the lease stops admitting: idle ten minutes, which
any admission that still fits restarts, or an hour old
(`docs/design/billing-503-reduction-2026-11.md`, option A).

`-starved-leases` says what the owner does (`fastpath/internal/owner/starved.go`):

- `log`, the release default: closes nothing, and writes
  `fastpath: owner starved shard workspace=... region=... shard=... mode=log
  leases=N free=F kept=P need=E headroom=H asked=A refused="..." admissions=K`
  at most once a minute per shard: `free` what the leases would return now,
  `kept` their allocation less what they consumed (open holds included),
  `need`
  the request's estimate and buffer, `headroom` what the refusal read outside
  leases, `asked` the refused top-up, and `admissions` the starved requests
  since the shard's last line.
- `close`: the same line with `mode=close`, and the leases that refused the
  request for room stop admitting (`Lease.Close`, the transition idleness and
  age take). Each keeps serving its holds; its next checkpoint returns its
  free room, and its final one ends it once no hold is open.
- `off`: neither.

**Before turning it on**, read a week of `log` lines beside the control
plane's `billing.lease_headroom_unavailable` lines for the same workspace and
minute. Expect every lease-headroom 503 episode to have starved lines, and
few starved lines outside one. Starved lines with no 503s are shards where a
close would move traffic to the synchronous path for nothing worse than a
lease taken again.

Turning it on, on a node created from the script that reads
`fastpath-starved-leases` (check: `gcloud compute instances describe NODE
--zone=ZONE --project=quill-cloud-proxy
--format='value(metadata.items.startup-script)' | grep -c starved-leases` is
not 0), with a pinned release that takes the flag
("Taking a pinned release"): in `infra/fastpath.tf` set

```hcl
fastpath_starved_leases = "close"
```

and apply (metadata, in place), then take each node by the unit rewrite, one
at a time, the other serving, as "The settle log's hedge" does: mark it
leaving, wait for its leases and the balancer, stop the unit, run
`sudo google_metadata_script_runner startup`, and read `-starved-leases close`
back from the running process. A reset is not enough. The way back is `"log"`
written there and each node taken the same way; `""` leaves the attribute off
and the release's default holds.

A node keeps the script it was created with (`ignore_changes =
[metadata_startup_script]`), so one created before the script read
`fastpath-starved-leases` never passes the flag and runs the release's
default, `log`: it takes `close` only once replaced ("For each node
replaced").

## The range of a region's nodes

The member table says nothing of a node's region
(`docs/design/fast-admission-regions.md`, section 5). A node that is given
`-region-range`, its region's subnet, counts another as its own cell's only if
its address is in it. Without the flag it counts them all, which is right while
one region has nodes.

So `fastpath_first_region_range` (`infra/fastpath_second_region.tf`) is true,
and every node of us-central1 runs with it, before a node of us-east4 is made.
The unit passes it only on a node made from the script that reads
`fastpath-region-range`, and the pinned release has to take the flag. A node with
the flag also publishes a marked message to a topic that it has lost (the
design's section 5, point 6), which an auditor or a stager of an older release
cannot read, and pages for. So the release comes first, everywhere, and the flag
after it:

1. A release that takes `-region-range` and knows the marked message (one that
   has `fastpath/internal/settlelog/reach.go`) is pinned ("Pinning a release"),
   with `fastpath_first_region_range` still `false`, and every node runs it.
   **Gate:** steps 3 and 4 of "Taking a pinned release" on each node, and no
   process of an older release is left: each node that went is off.
2. Only then `fastpath_first_region_range` is set to `true`, in a change of its
   own. Nothing that runs changes.
3. New nodes take the places of those that run ("A flag the unit passes", with
   its order). One node with the flag beside one without it is harmless: both
   addresses are in the range, and both run the release of step 1.
4. **Gate:** on every node this prints `10.128.0.0/20`:

   ```bash
   sudo cat /proc/$(systemctl show fastpath -p MainPID --value)/cmdline | tr '\0' '\n' | grep -x -A1 -e -region-range | tail -1
   ```

The way back is `false` and new nodes again, and only while us-east4 has no
node.

A node of us-east4 is given its range from the first, with what else its region
decides (`local.fastpath_cells`): the topics and subscriptions, the bucket that
it installs from, the control plane behind its edge, and `false` for the two
audits that look at the whole database (`-fleet-audit`, `-compare-records`),
which us-central1's nodes run. It is behind no balancer until
`fastpath_edge_regions` (`infra/fastpath_edge_backend.tf`) names its region.
What else has to be true before the first is made is in the design's section 9.

## The second region's check

Each node of `us-east4` runs `fastpath-check.timer` and `fastpath-check.service`
every minute (`loadgen -check`, `docs/design/fast-admission-regions.md` section
6), enabled by its `fastpath-cell-check` metadata attribute
(`infra/fastpath_second_region.tf`). Because the startup script passes `-check`,
`-front`, `-edge` and `-workspace` to `/opt/fastpath/loadgen`, **the pinned
release in `infra/fastpath.tf` must carry a `loadgen` that takes `-check` before
the first node of `us-east4` is made** (a release that omits `loadgen` logs a
warning and writes no timer; a release whose `loadgen` does not know `-check`
fails every run).

**The check's workspace has to be on.** It is `fastpath-synthetic`, our own, without an
API key, and a watch that trips in a load run turns it off and holds it: then every
check ends as `authorize_failed` with `authorized="off"`. Before the region's first
node, and whenever that is what a check says, read its state and its hold, and why it
was stopped:

```bash
gcloud spanner databases execute-sql trusted-router \
  --instance=trusted-router-nam6 --project=quill-cloud-proxy --priority=low \
  --sql="SELECT s.enabled, s.changed_at, h.reason, h.detail, h.held_at,
                (SELECT f.held_at FROM tr_fastpath_workspace_hold f
                 WHERE f.workspace_id = '*') AS all_stopped_at,
                EXISTS (SELECT 1 FROM tr_fastpath_kill k
                        WHERE k.kill_at = s.changed_at) AS off_by_disable_all
         FROM tr_fastpath_workspace s
         LEFT JOIN tr_fastpath_workspace_hold h ON h.workspace_id = s.workspace_id
         WHERE s.workspace_id = '8b682b96-d8ef-4631-b0ee-bbf41816f1f8'"
```

With `all_stopped_at` set, `disable-all` has stopped every workspace; with
`off_by_disable_all` true, this one was on until then. In either case leave it off, and
go on in `fastpath-turn-off.md`. Without a `reason` it has no hold of its own. If what
stopped it is over, audit it, and only if the audit exits 0 turn it on, from a serving
node (`FUNDED` is all that it was ever granted, in microdollars, as in `fastpath-p1.md`):

```bash
/opt/fastpath/fastpathctl -database $DB -funded $FUNDED audit 8b682b96-d8ef-4631-b0ee-bbf41816f1f8 &&
  /opt/fastpath/fastpathctl -database $DB enable 8b682b96-d8ef-4631-b0ee-bbf41816f1f8
```

The first check after it can still say `off` or `busy`, until the nodes have read the
switch and the workspace has its first lease. Later, too, one `busy` is no
fault. The workspace's lease ends every hour, and a check that comes in the second
before the next one is granted says `busy`. So can a node's check as another joins
the region or leaves it, while the owner of the workspace changes.

After each new `us-east4` node starts, read its first passing lines. Look for the new
node's own name: the lines of another node, and the policy below, say nothing of it:

```bash
gcloud logging read 'logName="projects/quill-cloud-proxy/logs/fastpath_journal" AND resource.labels.zone:"us-east4-" AND labels.unit="fastpath-check.service" AND jsonPayload.MESSAGE=~"^fastpath cell check: ok=true "' \
  --project=quill-cloud-proxy --freshness=15m --limit=10 \
  --format='table(timestamp,labels."compute.googleapis.com/resource_name",jsonPayload.MESSAGE)'
```

**Nothing goes on to the next step until Monitoring has a point of them**, from
after the apply that switched on `TR Fast path: second region cell check silent`.
That is the policy on their absence, on while `google_compute_instance.fastpath_node`
has a `us-east4` node, and it can page only once it has seen a first point: a timer
that never ran would stay silent for good, and lines in the log do not say that
Monitoring counts them. With `APPLY_TIME` as in `infra/README.md`, "After an apply",
where the answer is explained, too:

```bash
curl -sG -H "Authorization: Bearer $(gcloud auth print-access-token)" \
  https://monitoring.googleapis.com/v3/projects/quill-cloud-proxy/timeSeries \
  --data-urlencode 'filter=metric.type="logging.googleapis.com/user/fastpath_cell_check_ok" AND resource.type="gce_instance" AND resource.labels.zone=starts_with("us-east4-")' \
  --data-urlencode "interval.startTime=${APPLY_TIME}" \
  --data-urlencode "interval.endTime=$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
  --data-urlencode view=HEADERS
```

**To stop the check**, as when the cell is given up (`docs/design/fast-admission-regions.md`
section 7): its requests ask for a lease every minute, so no owner's lease goes idle
and closes while it runs. On each node of `us-east4`, first wait until this prints
`inactive`, since the script that runs at a start of the machine sets the timer up:

```bash
systemctl show google-startup-scripts -p ActiveState --value
```

Then stop the timer:

```bash
sudo systemctl disable --now fastpath-check.timer
```

A check that is under way ends by itself within 45 seconds: wait a minute, and read
no newer line of either kind. The nodes themselves go on, since their auditors and
stager still book and close what the cell has: none is stopped or taken out before
its leases are closed and its records staged, in the design's order. Start or
restart none of them meanwhile. A start sets the timer up again; if one happens,
stop its timer again. The silence policy pages a quarter of an hour later. Snooze
it first.

**The last node of the region** may leave messages that nothing reads then, though
every lease is closed and every record staged. One is the last message of a lease in
`auditor-us-east4`, which is acknowledged only after the lease's close has committed.
Another is in `stager-us-east4`: for as long as it runs, the node also finishes work of
the other region's leases, and publishes each outcome to its own region's record topic.
No charge is lost by either, but each subscription's lag pages. So five minutes after
the last node has stopped, read in Monitoring the `oldest_unacked_message_age` of both,
in points from after the stop. If one is not 0, start the node again and give the cell
up once more, in the same order: its start sets the timer up, and a check may have
asked for a lease before the timer is stopped. Then stop the node, and read both again.

The check does not wait until its leases are booked and closed. That is watched
by the policies that are there already (`infra/fastpath_alerts.tf`): the ones on
lag and on acknowledging take both regions' subscriptions, the nodes' own alert
lines page from every node, and the audits of the whole database, which
us-central1's nodes run, read the test workspace's rows whichever cell granted
its leases.

## The decide cache's wait

The decide path reads a key's facts and its workspace's credit rows from
the edge's cache (`gwstate.Cache`). An entry not used for a minute is not
refreshed, and 15 s later it is stale, so a key whose requests reach a node
more than about 75 s apart finds it stale every time and passes as
`cache.key`, as does a key the node has never seen or whose entry Python's
refusal evicted. `-edge-decide-cache-wait` (0 by default, at most 250ms)
has such a request wait for the strong read the miss starts anyway, and be
decided on what it read, rather than pass
(`docs/design/fast-admission-e2-decide.md` decision 2). The wait is a timer
of that length (`gwstate.Cache.LookupWithin`), started after the request's
first look at the cache and cancelled by nothing else, as the lookup has no
request context. A read seen at or past the wait's deadline, counted from
before that first look, is never taken. A wait that times out is counted
when its timer fires, so its time, and `cache_wait_ms_max`, can pass the
setting slightly. The wait is spent inside the decide path's 1.5 s budget
from the request's arrival (`DecideBudget`) and never extends it. It adds no read and
never widens what the edge decides on: the read began after the request
arrived, or within the facts' 15 s of it, and an eviction during the wait
discards it. A read slower than the wait passes the request as before.

The decide line counts it (`fastpath edge decide:`): `cache_miss` is the
period's lookups whose key entry was cold or stale, by why
(`cold.new`, `cold.evicted`, `cold.displaced`, `cold.negative`,
`cold.read_failed`, `cold.read_timeout`, `stale.idle`, `stale.unrefreshed`,
`stale.read_failed`, `stale.read_timeout`); with no wait each of them is a
`cache.key` pass. `cache_wait` counts the waits by what they came to
(`filled`, `unfilled`, `timed_out`), `cache_wait_ms_sum` and
`cache_wait_ms_max` their time. With the wait on, `passed["cache.key"]`
should fall to about `cache_wait["timed_out"]` plus `cache_wait["unfilled"]`,
and `answered` rise by part of `cache_wait["filled"]` (a filled request may
still pass a later gate, such as `key.budget_strict`). The decide shadow's
line carries `cache_read_timeouts` beside `cache_read_failures`.

Turning it on, one node first:

1. Pin a release that takes `-edge-decide-cache-wait` ("Pinning a
   release"). The decide line's `cache_miss` reads from then, with the wait
   still off: a week of it says how many `cache.key` passes the wait could
   take.
2. On a node created from the script that reads
   `fastpath-edge-decide-cache-wait` (17 and later; check: `gcloud compute
   instances describe NODE --zone=ZONE --project=quill-cloud-proxy
   --format='value(metadata.items.startup-script)' | grep -c
   decide-cache-wait` is not 0), set it for that node alone: in
   `infra/fastpath.tf`, the node's `for_each` entry takes
   `cache_wait = "100ms"`, every other entry keeps `cache_wait = ""`, and
   `fastpath_edge_decide_cache_wait` stays `""`.
   `tests/test_fastpath_edge_decide_cache_wait.py` holds the value to the
   script's rule, to a node from 17 on and to the decide path being on.
   Apply: the plan is one change, that node's metadata, in place. Then take
   the node by the unit rewrite, the other nodes serving:
   1. Mark it leaving: `sudo systemctl kill -s USR1 fastpath`.
   2. Wait for its leases (`fastpathctl node` exits 0, "For each node
      replaced" step 3) and for the balancer: `UNHEALTHY` for it in
      `gcloud compute backend-services get-health tr-fastpath-edge-backend --global`,
      then the authorize route's 24 s ("Turning the edge on").
   3. Stop the unit: `sudo systemctl stop fastpath`.
   4. Run the startup script again, which writes and starts the unit with
      the flag: `sudo google_metadata_script_runner startup`.
   5. Read `-edge-decide-cache-wait 100ms` back from the running process
      (`tr '\0' ' ' < /proc/$(systemctl show -p MainPID --value fastpath)/cmdline`),
      and check `fastpathctl node` says it serves again.

   A reset is not enough: systemd starts the unit from disk with its old
   arguments before the script runs. For every node at once, set
   `fastpath_edge_decide_cache_wait = "100ms"` instead and take each node
   the same way, one at a time.
3. Over an hour, compare the node's `passed["cache.key"]` share of its
   authorizes with the other node's, and check `cache_wait_ms_max` (about
   the wait; a little over it is the timer starting after the first look,
   above, while well over it is not), `slow` (no new `at_edge.decide`) and
   `unavailable`.

Turning it off. A node's own `cache_wait` comes after the fleet value in
its metadata and takes its place, so `fastpath_edge_decide_cache_wait`
alone turns nothing off where a node carries one: with the fleet value
`"0"` or `""`, a node whose `cache_wait` is `"100ms"` still carries
`100ms`. Either:

- **The values.** In `infra/fastpath.tf`, `cache_wait = ""` (or
  `cache_wait = "0"`) in every node's `for_each` entry, and
  `fastpath_edge_decide_cache_wait = ""` (or
  `fastpath_edge_decide_cache_wait = "0"`) if it was set. Apply, and take
  each node that carried a wait by the unit rewrite of step 2, one at a
  time, the other nodes serving. Read back from its process that
  `-edge-decide-cache-wait` is gone, or reads `0`.
- **The release before it.** Pin the release before #2903 ("Taking a
  pinned release") only with the attribute absent on every node: every
  node's `cache_wait` and `fastpath_edge_decide_cache_wait` `""`, never
  `"0"`. `"0"` still passes `-edge-decide-cache-wait 0`, a flag that release
  does not take, and its unit then stops before either role starts ("A flag
  the unit passes"). Each node takes the pin by a reset whose script run
  writes the unit, so it writes none of the flag once the attribute is
  absent. Once the release that writes `lease_id` has run on any node,
  never pin a release before #2903 or any release below the retirement
  guard release (`6cca24c2e`) ("Taking a pinned release"); turn the wait
  off with the values above instead.

The script refuses any value but `0` or `1ms` to `250ms`, and the attribute
without `fastpath-edge-decide` `"true"`, before writing the unit.

## The front door's publish wait and its minute line

A settle's full record goes to the record topic, and the front door waits
for its acknowledgement before it sends the settle to the owner or the
drain log (`docs/design/fast-admission-and-batched-settlement.md` §4.9).
Until the release that added `PublishMax`, that wait was 0.25 s: a publish
acknowledged later answered the settle `failed`, though the publish had
succeeded, and the control plane logged `fastpath pilot terminal undecided,
left to the drain ... why=settle: failed`. An async settle was then finished
by the drain; a settle on the synchronous fallback answered 503
(`async_settle.unavailable reason=finish_unconfirmed`), which pages as
"TR Gateway: billing path 5xx". It happened whenever the record topic's p99
publish latency passed 0.25 s, for minutes at a time, while the owners
answered terminals in milliseconds.

Since that release a publish may take up to 0.7 s, inside the same 1.2 s
answer budget and the control plane's unchanged 1.5 s
(`docs/design/fast-admission-pilot.md`). Past 0.25 s it takes the peer's
wait, then part of the owner's; a call left less than its wait that does not
answer is no evidence for a withdrawal or a revocation, and its terminal is
appended to the drain log with the cause `budget`.

Each node writes the front door's line once a minute, beside the owner's:

```
fastpath front door: published=N publish_max_ms=N published_late=N calls_short=N failed_publish_timeout=N failed_publish_error=N failed_gone=N failed_owner=N failed_append=N failed_disposition=N failed_admit_envelope=N
```

`published` counts settles whose full record was acknowledged,
`publish_max_ms` the longest wait for one, and `published_late` those past
0.25 s, each a settle the release before answered `failed`. `calls_short`
counts calls to owners and peers left less than their wait that did not
answer. The `failed_*` fields are the answers returned `failed`, by why: a
publish not acknowledged within 0.7 s (`publish_timeout`) or failed
(`publish_error`), the control plane's request ended first (`gone`), the
owner's own `failed` (`owner`), the drain log append failed (`append`), a
refused append's disposition read failed (`disposition`), or an owner's
admitted envelope failed `OpenWith` (`admit_envelope`). So the next
`why=settle: failed` names its cause in the node's journal:

```bash
gcloud logging read 'logName="projects/quill-cloud-proxy/logs/fastpath_journal" AND jsonPayload.MESSAGE:"fastpath front door:"' \
  --project=quill-cloud-proxy --freshness=30m --limit=20 \
  --format='table(timestamp,labels."compute.googleapis.com/resource_name",jsonPayload.MESSAGE)'
```

`failed_publish_timeout` climbing with `publish_max_ms` near 700 means the
record topic is slower than any wait the budget allows; compare its
`topic_send_request_latencies`. There is no flag: going back to the 0.25 s
wait is pinning the release before it ("Pinning a release"). Once the
release that writes `lease_id` has run on any node, never pin below the
retirement guard release (`6cca24c2e`) ("Taking a pinned release").

## The money settings: required tier, allowance and floor

`docs/design/fast-admission-widening.md`, (b) and step WS0 of section
8.2. The node takes `-required-tier`, `-allowance` and `-floor`, the
last two in microdollars, and the startup script passes each only when
the instance's metadata names it: `fastpath-required-tier`,
`fastpath-allowance`, `fastpath-floor`. With none of them a node runs
the release's defaults: tier 1, the allowance `1 << 50`, no floor, which
is why no attribute is removed to go back (the end of this section). The
script refuses a value the release would refuse (the tier
0 to 3; the allowance 10000000 to 1125899906842624; the floor 0 or
1000000 to 1125899906842624), so the unit keeps what it had. The design's
values at WS0 were tier 3, an allowance of 1000000000 ($1,000) and a floor
of 20000000 ($20), and the steps below are WS0's, with those values. The
tier is 1 since 2026-11-13 ("Lowering the required tier") and the floor
2000000 ($2) since 2026-11-20 ("Lowering the floor"). In this order, each
step done before the next starts:

1. **The release and the script.** A release that takes `-allowance` and
   `-floor` is pinned and every node runs it ("Taking a pinned release");
   `tests/test_fastpath_money_settings.py` holds the pin to that once any
   of the attributes is in `infra/fastpath.tf`. Every node runs a startup
   script that reads the attributes, which reaches the fleet through nodes
   added under new names, as "Turning the edge on" says; a node from
   before carries the attributes and passes nothing.
2. **The P1 synthetic workspace at effective tier 3.** An override alone
   stops at tier 1 without an approved owner, so the provisioner sets the
   override's identity bypass, which it refuses for a workspace with an
   API key or with funding other than its own grant. Dry run first, then
   `--apply`; `shards_after` must read 3 on every shard:

   ```bash
   uv run python scripts/provision_fastpath_p1_workspace.py --email operator@example.com --tier 3 --identity-bypass
   uv run python scripts/provision_fastpath_p1_workspace.py --email operator@example.com --tier 3 --identity-bypass --apply
   ```

   The production workspace holds two operator grants of $100 (provider
   `operator` in `tr_trust_event`), `fastpath_p1_funding_2026_10` and
   `fastpath_p1_funding_2026_10_b`, so both commands also take
   `--also-granted fastpath_p1_funding_2026_10_b`. A named event counts
   once and only as an operator's grant; any other trust event, or credit
   the named grants do not explain, still refuses the bypass.

3. **Every pilot workspace ready at the design's values.** For each
   workspace of `TR_FASTPATH_ENABLER_INCLUDE` (`scripts/deploy/fastpath_lists.sh`;
   the pilot's explicit set until the widening's WS2 emptied it for all
   mode),
   from a node:

   ```bash
   /opt/fastpath/fastpathctl -database $DB ready $WS -required-tier 3 -floor 20000000
   ```

   `ready` asks the grant's own check, read only (`store.GrantReadiness`):
   exit 0 when a grant could reach the workspace; 3 when one would be
   refused, with the refusal in `refused` (not enabled, in debt, paused, a
   shard below the tier or latched, or headroom not above the floor); 2 for
   a setting out of bounds or a malformed command, before the store is
   opened; 1 when the store cannot be read. Any exit but 0 stops here: a
   customer's workspace is expected at tier 3 with an approved owner, and
   one that is not is a finding, not a reason to lower the tier.
4. **The allowance against honest traffic.** At each pilot workspace's
   busiest hour, read `LeaseReserved` with
   `/opt/fastpath/fastpathctl -database $DB status $WS` (it exits 3 while
   the workspace is on; the answer is printed either way). If any is above
   a quarter of the allowance, 250000000, the allowance is four times the
   highest read instead, and the design note is amended with the new
   exposure bound before the next step.
5. **The re-pin (W8).** The three attributes go into the nodes' metadata
   in `infra/fastpath.tf`, `fastpath-required-tier = "3"`,
   `fastpath-allowance = "1000000000"` and `fastpath-floor = "20000000"`,
   with the allowance step 4 settled on, and are applied. A node takes
   them as it took the decide shadow's ("Turning the edge policy and the
   decide shadow on"), one at a time, the other serving: mark it leaving,
   wait for its leases and the balancer, stop the unit, run
   `sudo google_metadata_script_runner startup`, and read the running
   arguments from the process
   (`tr '\0' ' ' < /proc/$(systemctl show -p MainPID --value fastpath)/cmdline`):
   they must end in `-required-tier 3 -allowance 1000000000 -floor 20000000` (followed by
   `-fleet-audit` on a node with `fastpath-fleet-audit` set)
   before the next node is touched. Until every node is taken, a grant
   may still be made at today's values, so WS0's gate (section 8.2 of the
   design) counts from the last node's restart.

The way back is each value written back as it was before the change and
each node taken the same way, never an attribute removed: a node without
`fastpath-floor` runs with no floor at all, and one without
`fastpath-allowance` with the release's `1 << 50`, which bounds nothing.
(When this section was written the nodes ran the release's defaults, so
removing the three was the way back to them. It is not since.)

## Lowering the required tier: the lower tiers' allowances

`docs/design/fast-admission-widening.md` (b). Since 2026-11-12 the node also
takes `-allowance-tier2` and `-allowance-tier1`, from the metadata attributes
`fastpath-allowance-tier2` and `fastpath-allowance-tier1`; "0" or absent passes
no flag, and that tier takes no lease. The values are $250 for tier 2 and $100
for tier 1, each at most the tier above's, with the required tier lowered to 1.
Tier 0 never takes a lease. In this order, each step done before the next:

1. **The pin and the values together.** One change in `infra/fastpath.tf` pins
   a release whose command takes both flags and sets
   `fastpath_required_tier = "1"`, `fastpath_allowance_tier2 = "250000000"` and
   `fastpath_allowance_tier1 = "100000000"`; `tests/test_fastpath_money_settings.py`
   holds the pin to a release that takes them.
2. **New nodes, not resets.** A node keeps the startup script it was created
   with, and only the script from #2542 on reads the two attributes, so a
   reset of an older node brings it up with `-required-tier 1` and neither
   lower allowance (every lower-tier workspace refused). The values reach the
   fleet as every script change does ("Turning the edge on"): the same change
   adds `tr-fastpath-15` and `tr-fastpath-16` beside 13 and 14. Before the
   merge, the pinned release must be in the bucket
   (`gs://tr-fastpath-releases-quill-cloud-proxy/fastpath/<sha>/` holds
   `fastpath`, `fastpathctl` and `SHA256SUMS`), or the new nodes' startup
   script stops at the download. On each new node, read the running arguments
   back (`tr '\0' ' ' < /proc/$(systemctl show -p MainPID --value fastpath)/cmdline`);
   they must end in
   `-required-tier 1 -allowance 1000000000 -floor 2000000 -allowance-tier2 250000000 -allowance-tier1 100000000 -fleet-audit`
   (`-floor 20000000` until the floor was lowered on 2026-11-20, below).
   Then run the infrastructure apply once more so the edge instance groups
   list them, and wait for `HEALTHY` in
   `gcloud compute backend-services get-health tr-fastpath-edge-backend --global`.
   Move the pilot watches to a new node ("Turning the edge on", steps 1 to 4),
   then take 13 and 14 out one at a time: mark leaving, wait for their leases,
   for `UNHEALTHY` and the authorize route's 24 s, stop the unit; list them in
   `fastpath_edge_retiring` for one apply, then remove them.
3. **Readiness, with the lower tiers' allowances.** `fastpathctl ready`
   defaults both lower allowances to 0, so without them every tier-1 or tier-2
   workspace reads as refused (`RefusedTierAllowance`):

   ```bash
   /opt/fastpath/fastpathctl -database $DB ready $WS -required-tier 1 -floor 2000000 -allowance-tier2 250000000 -allowance-tier1 100000000
   ```

4. **Only then the enabler.** A separate change lowers
   `TR_FASTPATH_ENABLER_REQUIRED_TIER` in `scripts/deploy/fastpath_enabler_job.sh`
   to 1; `tests/test_fastpath_enabler_deploy.py` refuses an enabler tier below
   the nodes'. Lowered first, the enabler would turn on workspaces every grant
   still refuses, which costs each of their requests a front-door hop.

The way back is the required tier at 3 again (the lower allowances are then
not read), taken by each node the same way, and the enabler's tier first.

## Lowering the floor

`docs/design/fast-admission-widening.md` (b), amended 2026-11-20. The floor
is the headroom a grant leaves outside leases for the same workspace's
synchronous requests. It is not a fraud control: the required tier and the
allowances are. A grant is all or nothing, refused (`RefusedFloor`) unless
the workspace's headroom is at least the floor plus the lease asked, and an
ask is about a minute of the shard's spend, at least $0.01 and at most $10.
At $20 no balance under about $20 was ever leased. Since 2026-11-20 the
floor is $2, 2000000. It needs no release: the pinned release takes
`-floor` and nodes 15 and 16 ran the script that reads `fastpath-floor`, as
every node since does.
In this order, each step done before the next:

1. **The value.** One change in `infra/fastpath.tf` sets
   `fastpath_floor = "2000000"`. `tests/test_fastpath_money_settings.py`
   holds it to the catalog: the largest ordinary hold's output (16,384
   tokens at the highest credit rate, about $1.30 on 2026-11-20) fits under
   it once. The infrastructure apply changes the instances' metadata only:
   no node restarts, and each keeps the arguments its unit started with.
   The same change writes the value to
   `TR_FASTPATH_LEASE_HEADROOM_503_FLOOR_MICRO` in
   `scripts/deploy/rollout.sh`, which holds the authorize 503 for headroom
   in leases to the floor (below);
   `tests/test_fastpath_lease_headroom_floor.py` fails until the two are
   equal. The control plane takes it at its next deploy, and either one
   running ahead of the other is safe: it decides only which refusal a
   request already refused is answered.
2. **Each node, one at a time, the other serving**, as the money settings'
   step 5 says: mark it leaving, wait for its leases and the balancer, stop
   the unit, run `sudo google_metadata_script_runner startup`, and read
   the running arguments from the process
   (`tr '\0' ' ' < /proc/$(systemctl show -p MainPID --value fastpath)/cmdline`).
   They must end in

   ```
   -required-tier 1 -allowance 1000000000 -floor 2000000 -allowance-tier2 250000000 -allowance-tier1 100000000 -fleet-audit
   ```

   before the next node is touched. Until both nodes are taken a grant is
   made at whichever floor its owner runs, $20 or $2, which is safe either
   way.
3. **Readiness at the new floor**, for a workspace about to join, from a
   node:

   ```bash
   /opt/fastpath/fastpathctl -database $DB ready $WS -required-tier 1 -floor 2000000 -allowance-tier2 250000000 -allowance-tier1 100000000
   ```

   `ready` takes the floor it is given, not the nodes': at `-floor 20000000`
   it reports a workspace under $20 as refused that the nodes now lease.
4. **Only then the enabler's balances.** A separate change lowers
   `TR_FASTPATH_ENABLER_ENABLE_BALANCE_MICRO` and
   `TR_FASTPATH_ENABLER_DISABLE_BALANCE_MICRO` in
   `scripts/deploy/fastpath_enabler_job.sh`: the join balance to the floor
   and a dollar ($3), the leave balance to the floor ($2), which removes
   the band under the floor where a workspace that is on can never lease.
   A lease is still not promised just above the floor: the floor plus the
   whole amount asked must fit in the headroom, which reservations lower.
   `tests/test_fastpath_enabler_deploy.py` holds both to the nodes' floor:
   the join balance at least a dollar above it, the leave balance no lower
   than it. Lowered before the nodes, the enabler would turn on workspaces
   every grant still refuses, which costs each of their requests a
   front door hop. The same change raises `TR_FASTPATH_ENABLER_MAX_RANK`
   past the workspaces that become eligible: the rank is by lifetime
   usage, and a rank short of them leaves the smaller ones out and, past
   its margin, turns off workspaces already on. Read the enabler's next
   report: a run enables up to 500, so the first run after the deploy
   should turn on every eligible workspace (a dry run on 2026-11-20
   counted 114 to enable). That report's `enabled` is counted before its
   writes, so it still shows the old figure: read `writes.enabled` there,
   or `eligible` equal to `enabled` in the run after it, with nothing
   under `would_disable` for `rank`.
   Workspaces whose trust watermark is stale that run are counted
   `frozen` and join at a later one.

What to watch once the enabler's balances are down: the authorize 503s for
headroom in leases (`trustedrouter_gateway_lease_headroom_503`,
`docs/spanner-reliability.md`), the edge's `owner.busy` passes
(`fastpath-edge-decide.md`), and the enabler's report (`eligible`,
`would_enable`, `excluded.balance`). A synchronous hold above the headroom
a grant left, while leases hold the rest, is answered that 503 with
`Retry-After: 1`. A lease gives its unused allocation back only once it
stops admitting (ten minutes idle, an hour old, or its workspace off), so
the 503 can outlast the enclave's authorize retries and reach the client,
which may retry it.

The floor is also what gives a stale lease time to close before a balance
runs out, and with a $2 floor a fast spender can reach the bottom first
(2026-11-21: 13 requests of one workspace answered the 503 over three
minutes, until it bought credit). So the 503 is answered only while the
workspace's headroom, counting what its leases hold, is at least the floor
(`TR_FASTPATH_LEASE_HEADROOM_503_FLOOR_MICRO` in `rollout.sh`). Under it no
lease is topped up, a retry cannot help, and the answer is the
insufficient-credits 402, as with the 503 off. Each such 402 has a line
beside its `billing.insufficient_credits` one, which counts them and
carries the amounts read together (the headroom outside leases, what the
leases hold, and the floor their sum is under):

```
INFO trusted_router.routes.internal.gateway billing.lease_under_floor_402 workspace_id=WS key_id=K request_id=R reserved_microdollars=N estimated_microdollars=N available_microdollars=N lease_held_microdollars=N floor_microdollars=2000000
```

A workspace answered the 503 for minutes with its balance under the floor
means that setting is 0 or the control plane predates it. Setting it to 0
answers every such refusal the 503 again.

To take the first run's enables back, the enabler is no help: for a
changed fact it disables at most the larger of 20 and a tenth of the
enabled set in a run, and past that it disables none and alerts. So:
`fastpathctl enabler pause`, then `fastpathctl disable WS` for each
workspace on that run's own log line,

```
INFO trusted_router.fastpath_enabler fastpath_enabler.list enable=WS,WS,...
```

which names every workspace the run set out to enable. The same run's
`fastpath_enabler.report` line counts under `writes` how many of them it
did enable. Each `disable` revokes the workspace's leases and holds it,
reason `operator`, so the enabler leaves it off. That goes for one the run
did not enable too: it may still have leases open from a run that let it
go, and their streams end at the cutoff. Once the enabler is resumed,
`fastpathctl release WS` hands one back.

The way back, in this order. First `fastpathctl enabler pause`, so the
enabler writes nothing while its balances move. Then the enabler's
`TR_FASTPATH_ENABLER_DISABLE_BALANCE_MICRO` and
`TR_FASTPATH_ENABLER_ENABLE_BALANCE_MICRO` back up, the leave balance in
steps: a run that finds more workspaces to disable for their balance than
its guard allows (the larger of 20 and a tenth of the enabled set) disables
none of them and alerts `fastpath_enabler_mass_disable`, so raise the line
far enough for at most that many each run, resume, and repeat. Only then
`fastpath_floor = "20000000"` written out again in `infra/fastpath.tf`, by
reverting the change that lowered it (the tests that hold the enabler's
balances to the floor go back with it: at $20 the leave balance cannot be
both at the floor and under the least auto-refill threshold), and each
node taken as in step 2. Never the attribute removed: a node without
`fastpath-floor` runs with no floor at all. Raising the floor alone is
safe for money at any time, since a higher floor only refuses more grants,
and costs each affected request a front door hop until the enabler's
balances follow.

## Streams on the lease: the release order

`docs/design/fast-admission-streams.md` §10 ships streams in increments,
and three of its steps wait on the fleet's release, checked as "Taking a
pinned release" does:

1. Increment 2b, which turns on the owner's `RecordReapFloor` (each stream
   heartbeat's and hand-off's reap deadline in its record) and adds the
   skew allowance to the floor, is pinned only once every member runs
   increment 2, the release that reads the field (#2207). Until 2b an
   auditor that drains a lease reaps a stream at the heartbeat's deadline
   plus the grace, without the floor.
2. Python's increment 4, which sets `EchoGranted` and lets
   `fastpath_pilot_streams` admit streams, moves only once 2b is pinned on
   every owner and front door: a node from before increment 2 refuses a
   heartbeat carrying `EchoGranted`.
3. While any leased stream is open, no node's release goes below 2b, and
   the control plane's below Python's increment 3. To go further back, turn
   the streams settings off and wait out a hold's life (2 h 20 min) plus
   the grace plus the drain's overdue allowance first. Once the release
   that writes `lease_id` has run on any node, never pin any Go node below
   the retirement guard release (`6cca24c2e`) ("Taking a pinned release").

### Comparing the owner's heartbeat rules with the row's

From step 9 of `docs/design/fast-admission-terminals.md` a lease's owner holds a
stream's heartbeat to the rules that the row's transaction has: its sequence, its
endpoint, and no count lower than before. It does so on every node from the release
that has them, with no switch: the row refuses the same heartbeats first, so none
gets that far. To compare the two, the control plane asks an owner what it holds
(`Tell`), and puts to it, to judge and not to keep (`Check`), each heartbeat that
the row refused by one of those rules.

1. Pin that release on every node and the load generator ("Taking a pinned
   release"). A node from before it refuses a request with either member: a
   heartbeat with `Tell` is then a stream that ends, and a check, whose heartbeat
   the row had refused already, is one that nothing is learned from.
2. Then set `TR_FASTPATH_HEARTBEAT_RULES=true` in `scripts/deploy/rollout.sh`.
3. Read the totals of `heartbeat_rules` for a day
   (`docs/runbooks/fastpath-terminal-counts.md`): no `differs`, and no
   `fastpath.heartbeat_rules_differ` line. Each line has everything since its
   process started, so take the difference of two, not their sum; a process that
   started within the day is counted from nothing, also one that has its last line
   alone. `scripts/fastpath/comparison_day.py --of heartbeat` reads a day so. That
   day is no gate. Step 12's
   asks, beside it, that every heartbeat that arrived in its window has its end, and
   none ended `failed`; that at least a thousand were compared; and that each stream
   with one that ended `no_verdict`, `decided`, `other_sequence` or `not_asked`
   ended in its lease's books in time. That gate and what its window needs to count
   are in `docs/design/fast-admission-terminals.md`, section 8 (step 12) and 8.1,
   and nothing here replaces them.

Before any node goes back to a release before that one, set it to false, and wait
for that deploy in every region.

## Marking heartbeats

A leased stream whose authorization carries the second mark (`lease_mark =
'settle,hb'`) at admission has its heartbeats handled by its lease's owner
instead of the row's transaction (`docs/design/fast-admission-terminals.md`
section 5.2, and section 8, step 12). The second mark is set only beside the
first mark (`settle`), once at admission, and never changes on an open row.
Because heartbeats no longer extend `tr_reservation.expires_at`, a
second-marked stream's reservation expires at `fastpath_end_of_life` plus 300
seconds from admission. Whom new second marks go to is
`TR_FASTPATH_HEARTBEAT_MARK_WORKSPACES` and
`TR_FASTPATH_HEARTBEAT_MARK_PERCENT`, in `scripts/deploy/fastpath_lists.sh`.
Every workspace named on the list must be covered by the pilot and already have
its settles marked; any non-zero percent requires
`TR_FASTPATH_SETTLE_MARK_PERCENT=100`.

**Everything that reads a second mark is live before the first one.** In order:

1. **The policy's second mark list reaches every node before the routers
   publish it.** Every serving node and the load generator run a release with
   step 12's readers (`f2d71bb2e`, `#3802`, or later), which reads
   `fastpath_heartbeat_mark_workspaces` and `fastpath_heartbeat_mark_percent`
   in the signed edge policy and accepts `SettleOf.Endpoint` on `/v1/settle`
   for a second-marked open row whose settle names a retired endpoint. An older
   node refuses the whole edge policy once either member is published and
   refuses a settle that names `Endpoint`.
   **Gate:** on every serving node, `/opt/fastpath/release` is the pinned
   commit in `infra/fastpath.tf`, the running binary matches the installed
   `/opt/fastpath/fastpath` (step 3 of "Taking a pinned release"), and the
   node's `fastpath edge policy:` minute line shows fresh signed policies
   installing with no parse refusal. On the load generator
   (`tr-fastpath-loadgen`), which has no `fastpath` systemd unit and installs
   only `loadgen`, `fastpathwatch`, and `load-mix.json` (`infra/fastpath.tf`),
   verify `/opt/fastpath/release` against the pinned commit and check all three
   installed artifacts against the release's verified `SHA256SUMS`. It is off
   between runs: while it is, it runs no generator and there is nothing to
   verify, and it is checked when it is next started, before a run
   (`fastpath-p1.md`, "Before a run"):

   ```bash
   (
     set -euo pipefail
     release="$(cat /opt/fastpath/release)"
     pin="$(curl -sf -H 'Metadata-Flavor: Google' http://metadata.google.internal/computeMetadata/v1/instance/attributes/fastpath-release)"
     sums_want="$(curl -sf -H 'Metadata-Flavor: Google' http://metadata.google.internal/computeMetadata/v1/instance/attributes/fastpath-release-sums-sha256)"
     [ "$release" = "$pin" ]
     echo "loadgen release: $release"
     tmp="$(mktemp -d)"
     trap 'rm -rf "$tmp"' EXIT
     gcloud storage cp "gs://tr-fastpath-releases-quill-cloud-proxy/fastpath/${release}/SHA256SUMS" "$tmp/SHA256SUMS"
     echo "${sums_want}  ${tmp}/SHA256SUMS" | sha256sum -c -
     awk '$2 == "loadgen" || $2 == "fastpathwatch" || $2 == "load-mix.json" { if (!seen[$2]++) print $1 "  /opt/fastpath/" $2 }' "$tmp/SHA256SUMS" > "$tmp/want.sums"
     test "$(wc -l < "$tmp/want.sums")" -eq 3
     sha256sum -c "$tmp/want.sums"
   )
   ```

   Confirm the printed `release` equals `local.fastpath_release` in
   `infra/fastpath.tf`. `tests/test_fastpath_marked_heartbeats_fleet.py` holds
   the pinned release to reading both policy members and `SettleOf.Endpoint`.
2. **Step 8's settle marks, step 9's heartbeat rule comparison, step 11's edge
   settle answers, and the reference-difference alert are live.**
   `TR_FASTPATH_HEARTBEAT_FIELDS=true`, `TR_FASTPATH_HEARTBEAT_RULES=true`,
   `TR_FASTPATH_FULL_RECORD=true`, `TR_FASTPATH_MARKED_SETTLES=true`,
   `TR_FASTPATH_SETTLE_FOLLOWUPS=true`, and `TR_FASTPATH_EDGE_SETTLES=true` are
   on in every region. Step 8's settle marks already cover any workspace to be
   second-marked (or are at 100 percent before any non-zero heartbeat mark
   percent). Step 11 (Go answering settles, up to all of them, with
   `TR_FASTPATH_EDGE_SETTLE_PERCENT=100` and each of its sizes closed
   off) is live and complete before the first second mark (design
   section 8). The control-plane alert `heartbeat_divergence` in
   `infra/fastpath_control_plane_alerts.tf` is applied so both
   `fastpath.heartbeat_divergence` and `fastpath.heartbeat_rules_differ` page
   (design section 8.1).
3. **The routers of every region roll out with `TR_FASTPATH_MARKED_HEARTBEATS=true`
   and nobody second-marked.** `TR_FASTPATH_HEARTBEAT_MARK_WORKSPACES` is `""`
   and `TR_FASTPATH_HEARTBEAT_MARK_PERCENT` is `"0"` in
   `scripts/deploy/fastpath_lists.sh`. Only `trusted-router` (the four regions
   in `TR_CONTROL_PLANE_REGIONS`) reads these three settings;
   `trusted-router-settle-drain`, `trusted-router-public`, and
   `trusted-router-fastpath-enabler` read none of them. With the switch on and
   nobody marked, the signed edge policy leaves both second-mark members out,
   Python adds `X-TR-Heartbeat-Refusal-By` to heartbeat refusals, and no stream
   gets the second mark yet.
   **Gate:** every active `trusted-router` revision in all four regions prints
   `['true']`, and no older router revision still has instances left (checked
   with `instances_left.py --expect 4` as in "Stopping heartbeat marks, and
   going back", step 5):

   ```bash
   (set -o pipefail
   for at in trusted-router/us-central1 trusted-router/us-east4 trusted-router/europe-west4 \
     trusted-router/southamerica-east1; do
     rev=$(gcloud run services describe "${at%/*}" --region="${at#*/}" --project=quill-cloud-proxy \
       --format=json | python3 scripts/deploy/resolve_active_revision.py) || exit 1
     said=$(gcloud run revisions describe "$rev" --region="${at#*/}" --project=quill-cloud-proxy \
       --format=json | python3 -c 'import json,sys; print([v.get("value") for v in json.load(sys.stdin)["spec"]["containers"][0]["env"] if v["name"]=="TR_FASTPATH_MARKED_HEARTBEATS"])') || exit 1
     echo "$at $rev $said"
   done) || exit 1
   ```

4. **Step 12's gate has passed on the releases that run, once step 11 answers
   all.**
   Before the first second mark:
   - the synthetic match has passed on the releases being gated (the corpus,
     the calendar including a stream at the reservation's longest life, and the
     faults; design section 8.1);
   - step 11 is live and its size of all is closed off;
   - a gate of `heartbeat_rules`, a window of four hours or more or a whole day,
     begun at the S of step 11's size of all or later (never while step 11 is
     still off), has passed under
     "Closing off a heartbeat gate day, or a size" below; and
   - section 4.6's latency checks hold for that time (no section 4.6 page fired,
     99 percent of timed full records ready and written under 30 seconds, and
     zero `over_2m` and zero `untimed` in `close_off.py windows`).

**Then mark**, each size by a change of `TR_FASTPATH_HEARTBEAT_MARK_PERCENT` in
`scripts/deploy/fastpath_lists.sh` and its deploy to every `trusted-router`
region: a tenth (`10`), and then all (`100`), with a half (`50`) between them when
the tenth has too few, and with `TR_FASTPATH_SETTLE_MARK_PERCENT=100` at each. No size is one workspace by name,
since that file and this one are public. Each has a window of its own, four
hours or more of the standing comparison (section 8.1 of the design), and no size
begins before the window of the one before it is closed off. At each size, a hundredth
of the marked stream authorizations that step 12 would give the second mark is
left with `lease_mark = 'settle'` on Python's row path as the reference
(`fastpath_shares.held_back(authorization_id, 12)`), and its compared heartbeat
outcomes (`same` and `differs`) are counted in `held_back={...}` on
`metric=heartbeat_rules` keyed by end word and UTC admission hour
(`<word>@YYYY-MM-DDTHH`). Counting by admission hour lets `--size` include only
streams admitted in UTC hours starting at least 60 seconds after S (the
`HELD_BACK_CLOCK_SKEW_MS` clock-skew guard, so with S at 11:00 UTC the first
credited admission hour is 12:00), excluding streams admitted before the size
began and failing closed if `created_at` cannot be read. Every node
takes the new signed edge policy within two minutes of the last region's deploy
(the policy's 60 s lifetime plus refresh margin): a size begins then, and S is
written down. E is four hours or more after S and a day at most, and is written
down before anything is read for it. A size needs at least 1,000 second-marked
owner verdicts (`heartbeat_marked`) and at least 10 compared of its post-S
hundredth. A window with fewer gets a later E, and everything is read again for
that one. One that has too few after a day gets a later S: a process says its
hundredth for the last 28 hours of admission alone, and `comparison_day.py`
refuses a longer size. But a tenth with a hundred verdicts or more in its day is
read with `--size --tenth`, which asks for no more than those and for none of its
hundredth. The next size is then a half, and not all, and is read without `--tenth`.

A size is closed off, each before the next one begins and that of all before
step 14, once its `[S, E)` has passed every step of "Closing off a heartbeat gate
day, or a size" below, the list at its end included. What comes between one
window's end and the next one's start is in neither. That list holds then too, for
as long as a stream is second-marked, and an alert of it that fires then stops the
step as one within a window does.

### Closing off a heartbeat gate day, or a size

Step 12's gate (`docs/design/fast-admission-terminals.md` section 8, step 12,
and section 8.1) closes off either a gate `[S, E)`, which is a window of four
hours or more or, as in the examples here, a whole day, or a size window
`[S, E)` (where E is chosen and written down before reading, with the mark list
unchanged until close-off finishes).

1. **Read `heartbeat_rules` logs and the platform's served timestamps whole.**
   Take the logs from twenty minutes before S, so that the totals of before the
   last ten are there, to twelve minutes after E, since a difference within ten
   minutes of it is of the window and a process writes its totals once a minute.
   Run the reader only if each read exited 0 and returned fewer lines than its limit
   (if a read hits its limit, raise `--limit` and the number in `test` and read
   again). Always read logs up to `E + 12m` for the specific window being closed
   off rather than reusing a longer full-day export, because
   `comparison_day.py` takes each process's first complete post-end line and a
   process starting after `E` in a longer export can fail the earlier size.

   For the 24-hour gate day example (`2026-12-28T10:30:00Z` to
   `2026-12-29T10:30:00Z`), read logs through `2026-12-29T10:42:00Z` and served
   timestamps over `[S, E)`:

   ```bash
   gcloud logging read 'resource.type="cloud_run_revision"
     AND resource.labels.service_name="trusted-router"
     AND (textPayload:"metric=heartbeat_rules" OR textPayload:"fastpath.heartbeat_rules_apart" OR textPayload:"fastpath.heartbeat_rules_differ")
     AND timestamp>="2026-12-28T10:10:00Z" AND timestamp<="2026-12-29T10:42:00Z"' \
     --project=quill-cloud-proxy --limit=200000 \
     --format='value(labels.instanceId,timestamp,textPayload)' > hb_rules.txt \
     && test "$(wc -l < hb_rules.txt)" -lt 200000
   ```

   Take the served timestamps for `POST /internal/gateway/heartbeat` on
   `trusted-router` over `[S, E)` into `hb_served.txt` (each line `<instance>
   <timestamp>` in RFC 3339 UTC):

   ```bash
   gcloud logging read 'resource.type="cloud_run_revision"
     AND resource.labels.service_name="trusted-router"
     AND httpRequest.requestMethod="POST"
     AND httpRequest.requestUrl:"/internal/gateway/heartbeat"
     AND timestamp>="2026-12-28T10:30:00Z" AND timestamp<"2026-12-29T10:30:00Z"' \
     --project=quill-cloud-proxy --limit=200000 \
     --format='value(labels.instanceId,timestamp)' > hb_served.txt \
     && test "$(wc -l < hb_served.txt)" -lt 200000
   ```

   For the six-hour size example ending at `2026-12-28T16:30:00Z`, cut off the
   logs at `2026-12-28T16:42:00Z` and the served timestamps at
   `2026-12-28T16:30:00Z` into their own size files:

   ```bash
   gcloud logging read 'resource.type="cloud_run_revision"
     AND resource.labels.service_name="trusted-router"
     AND (textPayload:"metric=heartbeat_rules" OR textPayload:"fastpath.heartbeat_rules_apart" OR textPayload:"fastpath.heartbeat_rules_differ")
     AND timestamp>="2026-12-28T10:10:00Z" AND timestamp<="2026-12-28T16:42:00Z"' \
     --project=quill-cloud-proxy --limit=200000 \
     --format='value(labels.instanceId,timestamp,textPayload)' > hb_rules_size.txt \
     && test "$(wc -l < hb_rules_size.txt)" -lt 200000
   ```

   ```bash
   gcloud logging read 'resource.type="cloud_run_revision"
     AND resource.labels.service_name="trusted-router"
     AND httpRequest.requestMethod="POST"
     AND httpRequest.requestUrl:"/internal/gateway/heartbeat"
     AND timestamp>="2026-12-28T10:30:00Z" AND timestamp<"2026-12-28T16:30:00Z"' \
     --project=quill-cloud-proxy --limit=200000 \
     --format='value(labels.instanceId,timestamp)' > hb_served_size.txt \
     && test "$(wc -l < hb_served_size.txt)" -lt 200000
   ```

2. **Check completeness, zero errors, and traffic counts.**
   For a gate's window, pass its end as `--end` and no `--earlier`. For a gate
   day (24 hours from `--start`), pass repeatable `--earlier N` (up
   to seven prior gate days once the comparison has run a day) and
   `--explained PROCESS` for any process or instance ended by force (at most
   five, each verified in Cloud Run's instance log as nothing a compared
   heartbeat did). Save the reader's JSON summary to `hb-comparison.json` so
   step 3 binds `apart.txt` to its reported `start`, `end`, `apart` count, and
   `apart_sha256` digest of the sorted authorization list:

   ```bash
   python3 scripts/fastpath/comparison_day.py --of heartbeat \
     --start 2026-12-28T10:30:00Z --served hb_served.txt \
     --apart apart.txt hb_rules.txt > hb-comparison.json
   ```

   It exits 0 only when every heartbeat that arrived in its day has its end in
   the closed heartbeat vocabulary and none ended `failed` or `differs`
   (including boundary differences reflected across `[S, E)`'s closing lines,
   or `answered` or `asked`, or `heartbeat_marked`, since no stream has the
   second mark yet), `hb_served.txt` has at least one in-window
   request and every serving instance reported every ten minutes, at most five
   processes were ended by force and each is explained, every `apart` line is
   numbered without gaps, and at least 1,000 heartbeats (and half the mean of
   up to seven earlier days) were compared.

   For a size from S to E, run the same reader with `--size --end` on the
   size-specific log (`16:42` cutoff) and served (`16:30` cutoff) exports:

   ```bash
   python3 scripts/fastpath/comparison_day.py --of heartbeat --size \
     --start 2026-12-28T10:30:00Z --end 2026-12-28T16:30:00Z \
     --served hb_served_size.txt --apart apart.txt hb_rules_size.txt > hb-comparison.json
   ```

   It enforces every completeness, vocabulary, held-back increment, clock-skew,
   and zero-error check above over `[S, E)`, and exits 0 only when at least
   1,000 second-marked heartbeats received an owner verdict (`heartbeat_marked`,
   excluding Python pure-check refusals, `decided`, `deadline_passed`,
   `invalid`, refusals without an expected hold rule, and owner-unavailable
   503s) strictly within `[S, E)` (`served >= 1000`) and at least 10 step-12
   held-back heartbeats from streams admitted in UTC hours starting at least 60
   seconds after S and before E (`[S + 60s, E)`, the clock-skew guard, so with
   S at 11:00 UTC the first credited hour is 12:00) were compared strictly
   within `[S, E)` (`held_back_compared >= 10`). With `--tenth`, which is for a
   tenth with too few alone, it asks for 100 and for none of the hundredth.

3. **Check every stream counted apart ended in its lease's books in time.**
   `apart.txt` names each stream with a heartbeat that ended `no_verdict`,
   `decided`, `other_sequence`, or `not_asked`. Wait until at least 15 minutes
   past the last hold's `end_of_life` (or 2 hours 31 minutes past the lease's
   `expiry` for a lease whose owner crashed before logging the hold). If
   `hb-comparison.json` reports `"apart": 0` and `apart.txt` is empty, skip the
   two Spanner queries and run `heartbeat-apart` with `--start S --end E
   --comparison hb-comparison.json --apart apart.txt` alone. Otherwise read the
   authorizations, their admission fields, and their leases by primary key (up
   to 500 ids per file, low priority):

   ```bash
   gcloud spanner databases execute-sql trusted-router --instance=trusted-router-nam6 \
     --project=quill-cloud-proxy --priority=low --timeout=30s --format=json \
     --sql="SELECT a.authorization_id, a.workspace_id, a.key_hash, a.reservation_id, a.estimated_microdollars, COALESCE(a.idempotency_fingerprint, JSON_VALUE(a.payload, '$.idempotency_fingerprint')) AS idempotency_fingerprint, JSON_VALUE(a.payload, '$.idempotency_key') AS idempotency_key, a.lease_mark, JSON_VALUE(a.payload, '$.lease_mark') AS payload_lease_mark, a.lease_id, JSON_VALUE(a.payload, '$.fastpath_envelope') AS fastpath_envelope, JSON_VALUE(a.payload, '$.fastpath_end_of_life') AS fastpath_end_of_life, l.state, l.close_kind, l.expiry, l.closed_at, l.commit_version AS lease_commit_version FROM tr_gateway_authorization a LEFT JOIN tr_lease l ON l.workspace_id = a.workspace_id AND l.lease_id = a.lease_id WHERE a.authorization_id IN ('AUTH1', 'AUTH2')" \
     > apart-auths-1.json
   ```

   Then read every distinct `(workspace_id, lease_id)` returned above from
   `tr_lease`, `tr_lease_winners`, `tr_lease_hold`, and any reap rows in
   `tr_lease_drain` (along with every distinct `authorization_id` in
   `tr_lease_drain`) in one strong read by primary key (up to 50 leases per
   file, low priority). Returning the lease's own `state`, `close_kind`,
   `expiry`, `closed_at`, `lease_commit_version`, `holds_listed_seq`,
   `boundary_seq`, `gap_seq`, `pack_count`, `hold_count`, `drain_auth_count`,
   raw `p.pack` bytes, all `kind = 'reap'` drain rows, all distinct
   `tr_lease_drain` authorization IDs, and all remaining `tr_lease_hold` rows
   in one read binds pack, drain, and hold enumeration to the lease's closure,
   boundary, gap, listing state, and commit version at the same read timestamp,
   preserves pack version and winner work for strict decoding as Go
   `decodePackStrict` does, confirms no credited hold remains in
   `tr_lease_hold`, confirms no undecided drain terminal exists on a closed
   lease (`store/close.go`), and supplies the drain evidence to cross-check
   every auditor reap (both snapshot reaps and zero reaps):

   ```bash
   gcloud spanner databases execute-sql trusted-router --instance=trusted-router-nam6 \
     --project=quill-cloud-proxy --priority=low --timeout=30s --format=json \
     --sql="WITH leases AS (SELECT workspace_id, lease_id, state, close_kind, expiry, closed_at, commit_version, holds_listed_seq, boundary_seq, gap_seq FROM tr_lease WHERE (workspace_id = 'WS1' AND lease_id = 'LEASE1') OR (workspace_id = 'WS2' AND lease_id = 'LEASE2')) SELECT 'pack' AS row_kind, l.workspace_id, l.lease_id, l.state, l.close_kind, l.expiry, l.closed_at, l.commit_version AS lease_commit_version, l.holds_listed_seq, l.boundary_seq, l.gap_seq, (SELECT COUNT(*) FROM tr_lease_winners p2 WHERE p2.workspace_id = l.workspace_id AND p2.lease_id = l.lease_id) AS pack_count, (SELECT COUNT(*) FROM tr_lease_hold h2 WHERE h2.workspace_id = l.workspace_id AND h2.lease_id = l.lease_id) AS hold_count, (SELECT COUNT(DISTINCT d2.authorization_id) FROM tr_lease_drain d2 WHERE d2.workspace_id = l.workspace_id AND d2.lease_id = l.lease_id) AS drain_auth_count, p.commit_version, p.winner_count, p.pack, p.work_done_at, CAST(NULL AS STRING) AS authorization_id, CAST(NULL AS STRING) AS record_id, CAST(NULL AS INT64) AS charge, CAST(NULL AS INT64) AS estimate, CAST(NULL AS INT64) AS door_raise, CAST(NULL AS BYTES) AS record_digest, CAST(NULL AS BYTES) AS money, CAST(NULL AS INT64) AS snapshot_owner_seq, CAST(NULL AS STRING) AS cause FROM leases l LEFT JOIN tr_lease_winners p ON p.workspace_id = l.workspace_id AND p.lease_id = l.lease_id UNION ALL SELECT 'drain_reap' AS row_kind, d.workspace_id, d.lease_id, CAST(NULL AS STRING) AS state, CAST(NULL AS STRING) AS close_kind, CAST(NULL AS TIMESTAMP) AS expiry, CAST(NULL AS TIMESTAMP) AS closed_at, CAST(NULL AS INT64) AS lease_commit_version, CAST(NULL AS INT64) AS holds_listed_seq, CAST(NULL AS INT64) AS boundary_seq, CAST(NULL AS INT64) AS gap_seq, CAST(NULL AS INT64) AS pack_count, CAST(NULL AS INT64) AS hold_count, CAST(NULL AS INT64) AS drain_auth_count, CAST(NULL AS INT64) AS commit_version, CAST(NULL AS INT64) AS winner_count, CAST(NULL AS BYTES) AS pack, CAST(NULL AS TIMESTAMP) AS work_done_at, d.authorization_id, d.record_id, d.charge, d.estimate, d.door_raise, d.record_digest, d.money, d.snapshot_owner_seq, d.cause FROM leases l JOIN tr_lease_drain d ON d.workspace_id = l.workspace_id AND d.lease_id = l.lease_id WHERE d.kind = 'reap' UNION ALL SELECT DISTINCT 'drain_auth' AS row_kind, d.workspace_id, d.lease_id, CAST(NULL AS STRING) AS state, CAST(NULL AS STRING) AS close_kind, CAST(NULL AS TIMESTAMP) AS expiry, CAST(NULL AS TIMESTAMP) AS closed_at, CAST(NULL AS INT64) AS lease_commit_version, CAST(NULL AS INT64) AS holds_listed_seq, CAST(NULL AS INT64) AS boundary_seq, CAST(NULL AS INT64) AS gap_seq, CAST(NULL AS INT64) AS pack_count, CAST(NULL AS INT64) AS hold_count, CAST(NULL AS INT64) AS drain_auth_count, CAST(NULL AS INT64) AS commit_version, CAST(NULL AS INT64) AS winner_count, CAST(NULL AS BYTES) AS pack, CAST(NULL AS TIMESTAMP) AS work_done_at, d.authorization_id, CAST(NULL AS STRING) AS record_id, CAST(NULL AS INT64) AS charge, CAST(NULL AS INT64) AS estimate, CAST(NULL AS INT64) AS door_raise, CAST(NULL AS BYTES) AS record_digest, CAST(NULL AS BYTES) AS money, CAST(NULL AS INT64) AS snapshot_owner_seq, CAST(NULL AS STRING) AS cause FROM leases l JOIN tr_lease_drain d ON d.workspace_id = l.workspace_id AND d.lease_id = l.lease_id UNION ALL SELECT 'hold' AS row_kind, h.workspace_id, h.lease_id, CAST(NULL AS STRING) AS state, CAST(NULL AS STRING) AS close_kind, CAST(NULL AS TIMESTAMP) AS expiry, CAST(NULL AS TIMESTAMP) AS closed_at, CAST(NULL AS INT64) AS lease_commit_version, CAST(NULL AS INT64) AS holds_listed_seq, CAST(NULL AS INT64) AS boundary_seq, CAST(NULL AS INT64) AS gap_seq, CAST(NULL AS INT64) AS pack_count, CAST(NULL AS INT64) AS hold_count, CAST(NULL AS INT64) AS drain_auth_count, CAST(NULL AS INT64) AS commit_version, CAST(NULL AS INT64) AS winner_count, CAST(NULL AS BYTES) AS pack, CAST(NULL AS TIMESTAMP) AS work_done_at, h.authorization_id, CAST(NULL AS STRING) AS record_id, CAST(NULL AS INT64) AS charge, CAST(NULL AS INT64) AS estimate, CAST(NULL AS INT64) AS door_raise, CAST(NULL AS BYTES) AS record_digest, CAST(NULL AS BYTES) AS money, CAST(NULL AS INT64) AS snapshot_owner_seq, CAST(NULL AS STRING) AS cause FROM leases l JOIN tr_lease_hold h ON h.workspace_id = l.workspace_id AND h.lease_id = l.lease_id" \
     > apart-winners-1.json
   ```

   Pass `--start`, `--end`, `hb-comparison.json`, `apart.txt`, and all batch
   files to `close_off.py heartbeat-apart`, matching the exact `[start, end)`
   window that step 2 wrote to `hb-comparison.json`. For the 24-hour day
   example above (ending `2026-12-29T10:30:00Z`):

   ```bash
   python3 scripts/fastpath/close_off.py heartbeat-apart --start 2026-12-28T10:30:00Z \
     --end 2026-12-29T10:30:00Z --comparison hb-comparison.json \
     --apart apart.txt --auths apart-auths-1.json --winners apart-winners-1.json
   ```

   For the size example above (ending `2026-12-28T16:30:00Z`), pass the same
   `--end` that `comparison_day.py --size` used:

   ```bash
   python3 scripts/fastpath/close_off.py heartbeat-apart --start 2026-12-28T10:30:00Z \
     --end 2026-12-28T16:30:00Z --comparison hb-comparison.json \
     --apart apart.txt --auths apart-auths-1.json --winners apart-winners-1.json
   ```

   It exits 0 only when `hb-comparison.json` passed for heartbeat on the exact
   `[start, end)` window, `apart.txt` is sorted and matches `apart` and
   `apart_sha256`, every apart row binds uniquely to its own valid stream
   envelope, microsecond-matched `fastpath_end_of_life` (`gwauth.EndOfLifeText`),
   agreeing `lease_mark` and `payload_lease_mark`, and row admission digest
   (`marks.Admission`, checked as `frontdoor.go` does and required for marked
   rows), every queried lease in the winners export is bound to the
   authorization export's closure and `lease_commit_version` with complete pack
   coverage decoded strictly as Go `decodePackStrict` does, and every
   authorization has either:
   - a single winner in `tr_lease_winners` (`settle`, `refund`, `release`, or a
     `reap` backed by valid section 8 evidence: either a snapshot reap with
     `snap > 0`, valid `counts`, and valid `endpoint`, confirmed by its matching
     `tr_lease_drain` row when `from_drain` is true, or a drain zero reap with
     `charge = 0` confirmed by its `tr_lease_drain` row with
     `snapshot_owner_seq = 0`) with `work_done_at` non-null and no later than
     its envelope's full `end_of_life` plus 15 minutes, or
   - no winner and an unlisted lease (`holds_listed_seq IS NULL`) observed
     closed by the auditor (`state = 'closed'`, `close_kind = 'auditor'`) in
     the winners export itself with `closed_at` no earlier than `expiry` plus
     2 hours 21 minutes (`MaxLife` 2 h 20 m plus `Grace` 1 m) and no later than
     `expiry` plus 2 hours 31 minutes (+ `DrainOverdue` 10 m).

   Exit 1 means one or more streams failed the gate; exit 2 means an input file
   was truncated, incomplete, malformed, stale, mismatched to the window or
   `apart_sha256`, duplicate, contradictory, or missed a lease or pack. Keep
   `hb-comparison.json`, `apart.txt`, `apart-auths-*.json`, and
   `apart-winners-*.json` on the operator's machine; write down only the
   summary counts.

4. **Check section 4.6 latency bounds and include delayed work.**
   For every gate day and every heartbeat size `[S, E)`:
   - **Include delayed work past `E`.** Run steps 1 and 2 of "Closing off a
     day, or a size" with `E` as the end: `close_off.py age --end E age.json`,
     and again with `--region REGION` for every other region with nodes, to find
     `T` after `E`, then the store close-off query (`closeoff-1.json`,
     `closeoff-2.json`, and so on) after `T` checked with `close_off.py
     waiting` until `undecided = 0` and `still_waiting = 0`. Let `R` be when
     that last store read returned, and wait about 20 minutes after `R` so the
     record comparer has finished reading `window_of(R)`.
   - **Select covering windows for a size starting within a minute.** A
     heartbeat size starts two minutes after the last region's deploy (for
     example, `S = 2026-12-28T10:32:17Z`), which need not sit on a ten-minute
     boundary. Choose covering windows by flooring `S` down to its containing
     ten-minute boundary (`W_start = floor_10m(S)`, here `2026-12-28T10:30:00Z`)
     and reading through `window_of(R)`. Read `fastpath_journal` comparer lines
     whole from `timestamp >= W_start` onward into `windows.txt` using the
     whole-read log command in step 3 of "Closing off a day, or a size" (with
     `wc -l < limit`).
   - **Determine the timed-full-record denominator.** Do not use `--of` for a
     heartbeat size: `--of` represents step 8's count of marked settles and
     enforces `compared >= N + 10`. For a 24-hour gate day aligned to a
     ten-minute boundary, run `close_off.py windows --from S --through R
     --day-end E windows.txt`. For any other gate or heartbeat size `[S, E)`
     (including a mid-minute start like `10:32:17Z` or a duration shorter than
     24 hours), run `close_off.py windows` with `--size-end`:

     ```bash
     python3 scripts/fastpath/close_off.py windows --from 2026-12-28T10:32:17Z \
       --through 2026-12-28T16:45:00Z --size-end 2026-12-28T16:32:17Z windows.txt
     ```

     It checks every covering window from `floor_10m(S)` (`10:30:00Z`) through
     `window_of(R)` (`16:40:00Z`) for completeness, zero `differing`,
     `record_missing`, `row_missing`, `over_2m`, and `untimed`, `python_short`
     within `--too-large`, and total `late` full records (including delayed
     work settled before `E` whose packs finished up to `R`). Its section 4.6
     denominator (`hundredth_of`) is `timed - short_timed` (timed full records)
     summed only over complete ten-minute windows wholly inside `[S, E)` (from
     `ceil_10m(S)`, here `10:40:00Z`, through `floor_10m(E)`, here ending
     `16:30:00Z`), so quick settles before `S` or after `E` never inflate the
     denominator while any late record in the covering windows counts against
     the size.

**While any stream is second-marked**, all of these hold, and a size with one
that does not does not count:

- None of `heartbeat_divergence` (which pages on both
  `fastpath.heartbeat_divergence` and `fastpath.heartbeat_rules_differ`),
  `leased_reap_overdue`, `settled_without_intent`, `drain_overdue`,
  `pending_work_overdue`, `settle_quarantined`, `record_compare_diff`,
  `record_compare_late`, or the settle follow-ups' two alerts has fired
  (`fastpath-alerts.md`).
- No `fastpath.heartbeat_rules_differ` line has appeared, and
  `comparison_day.py --of heartbeat --size` (step 2 above) reports zero
  `differs` and zero `failed`.
- Section 4.6 latency checks hold over the size (step 4 above): delayed
  work is closed off through `R`, every covering window from `floor_10m(S)`
  through `window_of(R)` is whole with zero `over_2m` and zero `untimed`, and
  99 percent of timed full records (`timed - short_timed` over the complete
  windows inside `[S, E)`) are ready and written under 30 seconds in
  `close_off.py windows`.
- The number of open second-marked rows goes down as well as up and stays
  small, read by its index `tr_gateway_authorization_by_mark`:

  ```bash
  gcloud spanner databases execute-sql trusted-router --instance=trusted-router-nam6 \
    --project=quill-cloud-proxy --priority=low --timeout=10s \
    --sql="SELECT COUNT(*) AS open_second_marked FROM tr_gateway_authorization@{FORCE_INDEX=tr_gateway_authorization_by_mark} WHERE lease_mark = 'settle,hb' AND settled = FALSE"
  ```

- `leased_wire` counts settled second-marked streams under `seq=lease`, and
  `fastpath owner:` (`settle_seq_*`) and `fastpath drain_settle_seq:` keep
  reporting stream heartbeat sequence classes (`fastpath-terminal-counts.md`,
  `fastpath-alerts.md`).

### Stopping heartbeat marks, and going back

To stop in a hurry, set `TR_FASTPATH_HEARTBEAT_MARK_WORKSPACES=""` and
`TR_FASTPATH_HEARTBEAT_MARK_PERCENT="0"` in `scripts/deploy/fastpath_lists.sh`
and deploy `trusted-router` to every region. New streams stop receiving the
second mark within two minutes of the last region's deploy (the edge policy's
60 s lifetime plus refresh margin). Live second-marked streams keep
`lease_mark = 'settle,hb'` and finish on the lease. This is enough for a fault
in second-marked heartbeats and is all that is done in a hurry.

**`TR_FASTPATH_MARKED_HEARTBEATS` and either reader (Python router code or Go
node pin) go back only once the lease census has passed and a fresh
zero-open-row check after the census confirms no second-marked stream remains
(up to 2 h 20 min).** A paused admission can insert a `lease_mark =
'settle,hb'` row after an earlier zero-open-row check (design section 4.1), so
the applied census and a fresh zero-open-row check are required before
reverting either reader, whatever goes back. A router without step 12's code
would write heartbeats to a second-marked row or fail to send `Endpoint` when
settling a retired endpoint on an open second-marked row, and a Go node from
before `f2d71bb2e` refuses both the second-mark policy members and
`SettleOf.Endpoint`. In order:

1. Unmark first: set `TR_FASTPATH_HEARTBEAT_MARK_WORKSPACES=""` and
   `TR_FASTPATH_HEARTBEAT_MARK_PERCENT="0"` in
   `scripts/deploy/fastpath_lists.sh`, deploy `trusted-router` to every region,
   and let T be two minutes after the last region's deploy.
2. Wait at least an hour after T and run the lease census with `-yes` and that
   T until it exits 0 ("Backfilling `lease_id` and running the lease census").
   Its applied `admit_floor` floors refuse any paused admission that could
   still insert a second-marked row after T. This step is required whether
   rolling back only Python, only Go, or both.
3. After the applied census exits 0, wait until every live second-marked stream
   has finished (up to 2 h 20 min after T) and confirm with a fresh read that
   `open_second_marked` (the `tr_gateway_authorization_by_mark` index count
   above) is 0. If any open second-marked row stays past its `end_of_life` plus
   2 h 40 min, resolve it as `leased_reap_overdue` or `settle_quarantined`
   (`fastpath-alerts.md`), then re-run the census with T and confirm a fresh
   `open_second_marked` count of 0 before going on.
4. Set `TR_FASTPATH_MARKED_HEARTBEATS=false` and, since a router does not
   start with it on without the marks, `TR_FASTPATH_EDGE_HEARTBEATS=false`
   (the heartbeat route at weight `0` first, by "Raising the heartbeat route
   weight"; nor does it start with that off and
   `TR_FASTPATH_EDGE_HEARTBEAT_PERCENT` other than `0`, or a workspace in
   `TR_FASTPATH_EDGE_HEARTBEAT_WORKSPACES`, so step 14 is stopped before it, "To
   stop" in "Answering heartbeats") in `scripts/deploy/rollout.sh`, together with
   the tests that hold them
   (`test_the_deployed_marks_are_ones_the_settings_start_with` in
   `tests/test_fastpath_lists.py`,
   `test_the_switch_is_a_literal_once_with_its_comment` in
   `tests/test_fastpath_marked_heartbeats_fleet.py` and
   `test_the_stop_names_both_files_that_have_the_size` in
   `tests/test_fastpath_answering_heartbeats_runbook.py`), deploy `trusted-router`
   to every region, and run the four-region loop from step 3 of the rollout
   prerequisites above (checking for `['false']`), saving its lines to
   `hb-serving.txt` and noting `DEPLOYED` as when the last region's deploy
   ended.
5. **Gate: no router instance with `TR_FASTPATH_MARKED_HEARTBEATS=true` is
   left.** Check over ten minutes beginning after `DEPLOYED` (ending at least
   five minutes ago) that only the four serving `trusted-router` revisions have
   instances:

   ```bash
   DEPLOYED=2026-12-28T12:00:00Z
   times=$(python3 -c 'import datetime as d; now = d.datetime.now(d.timezone.utc); print(*((now - d.timedelta(minutes=m)).strftime("%Y-%m-%dT%H:%M:%SZ") for m in (15, 5)))') \
     && read -r START END <<< "$times" \
     && token=$(gcloud auth print-access-token) \
     && curl -fsS -G -H "Authorization: Bearer $token" \
     https://monitoring.googleapis.com/v3/projects/quill-cloud-proxy/timeSeries \
     --data-urlencode 'filter=metric.type="run.googleapis.com/container/instance_count" AND resource.labels.service_name="trusted-router"' \
     --data-urlencode "interval.startTime=$START" \
     --data-urlencode "interval.endTime=$END" \
     --data-urlencode 'aggregation.alignmentPeriod=60s' \
     --data-urlencode 'aggregation.perSeriesAligner=ALIGN_MAX' \
     --data-urlencode 'aggregation.crossSeriesReducer=REDUCE_SUM' \
     --data-urlencode 'aggregation.groupByFields=resource.labels.service_name' \
     --data-urlencode 'aggregation.groupByFields=resource.labels.location' \
     --data-urlencode 'aggregation.groupByFields=resource.labels.revision_name' \
     > instances.json \
     && python3 scripts/fastpath/instances_left.py --serving hb-serving.txt --expect 4 --after "$DEPLOYED" --start "$START" --end "$END" < instances.json
   ```

   Re-run the four-region loop into `hb-serving-after.txt` and verify
   `cmp hb-serving.txt hb-serving-after.txt`.
6. Only after steps 1 to 5 may either reader go back: router code before step
   12, or a Go node pin below `f2d71bb2e` (following step 10's settle route and
   `TR_FASTPATH_EDGE_SETTLES` rollback order too, and never pinning any Go node
   below `6cca24c2e` once `lease_id` has been written). Any newer permanent
   release floor still holds: step 17's, for routers, nodes and the settle drain,
   are in "The releases do not go back" of "Requests that do not stream", which
   may ask for a stop of its own first.

## Answering heartbeats

Step 14 of `docs/design/fast-admission-terminals.md` (sections 5.2 and 8): for
the workspaces that the edge policy names, the edge answers a second-marked
heartbeat once it has checked and priced it and the lease's owner has given its
verdict, and Python never sees it. Whose heartbeats those are is
`TR_FASTPATH_EDGE_HEARTBEAT_WORKSPACES` and
`TR_FASTPATH_EDGE_HEARTBEAT_PERCENT`, in `scripts/deploy/rollout.sh` beside
`TR_FASTPATH_EDGE_HEARTBEATS`.

A heartbeat that the edge asks the owner about and gets nothing to answer with
(`asked.<reason>`) goes on to Python, which asks the owner itself, as it does for
every one that the edge passes: the owner takes the same heartbeat twice as once.
One stream in a hundred of those whose heartbeats the edge would answer is
Python's at every size, and is compared as in step 13; so is every second-marked
stream of a workspace that the edge does not answer yet.

**Before the first size**, all of these hold:

1. The corpus, the calendar and the faults have passed on the releases that run
   (section 8.1 of the design), and each heartbeat verdict that production
   counted has its case, by the rule of "Answering settles" for a shape.
2. Step 12's last size, every workspace, is closed off ("Marking heartbeats").
3. What the last two paragraphs of "Raising the heartbeat route weight", step 5,
   ask, of a window on the releases that still run. The route is still at weight
   `100`.
4. No router withholds the answers. A router that is read-only, or whose limit of
   a request's body or of the time to read one is not the edge's own, publishes a
   policy that names nobody (`edge_heartbeats` in
   `src/trusted_router/services/edge_policy_publisher.py`), and the edge would
   answer in turns with whichever policy came last.

   ```bash
   (set -o pipefail
   for region in us-central1 us-east4 europe-west4 southamerica-east1; do
     rev=$(gcloud run services describe trusted-router --region="$region" --project=quill-cloud-proxy \
       --format=json | python3 scripts/deploy/resolve_active_revision.py) || exit 1
     said=$(gcloud run revisions describe "$rev" --region="$region" --project=quill-cloud-proxy \
       --format=json | python3 -c 'import json,sys; env=json.load(sys.stdin)["spec"]["containers"][0]["env"]; print([[v.get("value", v.get("valueFrom")) for v in env if v["name"].upper() == n] for n in ("TR_READ_ONLY", "TR_MAX_REQUEST_BODY_BYTES", "TR_REQUEST_BODY_READ_TIMEOUT_SECONDS", "TR_FASTPATH_EDGE_HEARTBEATS", "TR_FASTPATH_EDGE_HEARTBEAT_WORKSPACES", "TR_FASTPATH_EDGE_HEARTBEAT_PERCENT")])') || exit 1
     echo "$region $rev $said"
   done) || exit 1
   ```

   It exits 0, and each of the four regions prints
   `[[], [], [], ['true'], [], []]`. After a size's deploy, the last is the
   size's percent, as `['10']`, and the others are as they were. A setting that is
   read from a secret, or is there twice, is to be taken out first.

**Then the sizes**: a tenth (`10`), and then all (`100`), with a half (`50`)
between them when the tenth has too few, each by a change of
`TR_FASTPATH_EDGE_HEARTBEAT_PERCENT` in `scripts/deploy/rollout.sh`, where the
first size adds it, and of the test that holds it (`tests/test_fastpath_lists.py`),
and its deploy to every region. No size is one workspace by name, since this file
and that one are public. Each has a window of its own, four hours or more of the
standing comparison (section 8.1 of the design), and no size begins before the
window of the one before it is closed off. When a size starts and may end, S and
E, and what a tenth with too few is, are as "Answering settles" has them.

**While a size runs**, look at it each hour, and stop (below) at once when any of
these is so:

- a `fastpath.heartbeat_differs` line, which pages (`fastpath-alerts.md`). It
  blocks the next size, and the size's window begins again, with a new S, once
  its cause is mended on every node and router;
- a page of a policy whose name begins `TR Fast path`, or of `TR Gateway:
  billing path 5xx`;
- a page that section 4.6 of the design names, or one of those in the list
  "While any stream is second-marked" of "Marking heartbeats";
- a node that is not `HEALTHY` in `tr-fastpath-edge-backend` when nobody is
  replacing it.

**A size is closed off** a quarter of an hour or more after E:

1. Take `heartbeats.log`, `heartbeat_passes.log`, `heartbeat_nodes.txt` and
   `heartbeat_served.txt` by the reads of `$HOME/.tr-heartbeat-weight/steps.md`
   ("Raising the heartbeat route weight", step 5), with this window's times, and
   hold each to its limit as there.

2. Read them as a size:

   ```bash
   python3 scripts/fastpath/comparison_day.py --of edge_heartbeat --size \
     --start 2026-12-30T14:00:00Z --end 2026-12-30T18:00:00Z \
     --served heartbeat_served.txt --passes heartbeat_passes.log heartbeats.log
   ```

   with S and E in place of the times, and with `--tenth` for a tenth with too few
   alone. It exits 0 only if every heartbeat that arrived has its end and every
   node reported, as in step 13; none differs, failed or hit `passed.no_rules`,
   and no owner gave a verdict that is not as the rules have it (`asked.accepted`,
   `asked.stale`, `asked.rejected`, `asked.invalid`); the edge answered a thousand
   or more by their owner's verdict (`served`), which leaves out what it refused
   by itself; and ten or more of the hundredth were compared
   (`held_back_compared`). With `--tenth` a hundred answered are enough, and of
   the hundredth none has to be compared. A process whose totals stop without `last=1` is
   explained as in step 13.
3. In what it printed, the `asked.<reason>` ends and `unwritten` together are no
   more than one in a hundred of the `answered.<reason>` ends. More is no wrong
   answer: Python gave the first theirs, and the second's caller had gone. But the
   edge is not doing what the step is for: find out why before the next size.
4. All of the list "While any stream is second-marked" held in the window, with
   its latencies read by step 4 of "Closing off a heartbeat gate day, or a size"
   for this S and E, and Python's heartbeat counts (`hb_rules_size.txt` and
   `hb_served_size.txt`, taken by step 1 of that section for this S and E) read
   without step 12's traffic minimums:

   ```bash
   python3 scripts/fastpath/comparison_day.py --of heartbeat --size --no-least \
     --start 2026-12-30T14:00:00Z --end 2026-12-30T18:00:00Z \
     --served hb_served_size.txt hb_rules_size.txt
   ```

   with S and E in place of the times. It exits 0 only when every router process
   reported whole and nothing failed or differed, even when most routers saw no
   heartbeat in the window. It reads a day at most. With an E later than that
   (a tenth with too few), run it over parts of the window, with the same two
   files: the first begins at S, each other where the one before it ended or
   earlier, the last ends at E, and each is from four hours to a day long. Each
   has to exit 0. Of the 25 hours from `2026-12-30T14:00:00Z` to
   `2026-12-31T15:00:00Z`, they are:

   ```bash
   python3 scripts/fastpath/comparison_day.py --of heartbeat --size --no-least \
     --start 2026-12-30T14:00:00Z --end 2026-12-31T14:00:00Z \
     --served hb_served_size.txt hb_rules_size.txt &&
   python3 scripts/fastpath/comparison_day.py --of heartbeat --size --no-least \
     --start 2026-12-31T11:00:00Z --end 2026-12-31T15:00:00Z \
     --served hb_served_size.txt hb_rules_size.txt
   ```

**A deploy that ended on the way** is undone as in "Answering settles", with the
heartbeat route in the place of the settle route.

**To stop**, set `TR_FASTPATH_EDGE_HEARTBEAT_PERCENT` to `0`, in
`scripts/deploy/rollout.sh` and where `tests/test_fastpath_lists.py` has the size,
both in one change, since CI refuses the one without the other, and deploy every
region, until the look at the routers above prints
`[[], [], [], ['true'], [], ['0']]` of each. A deploy whose billing gate rolls it
back, since the edge itself answers with a 5xx, is no stop: then the heartbeat
route goes to weight `0` first ("6. The way back" in
`$HOME/.tr-heartbeat-weight/steps.md`, step 2). A stop is never the size before:
the workspaces of that one would still be answered by the edge. Python answers
every heartbeat that arrives once every node has installed a policy from after
the last region's deploy, or, for a node that does not say so, two minutes after
that deploy. Nothing else moves: a stream keeps its marks, and its next heartbeat
goes through Python to the same owner. The marks stay on: they stop only for a
fault of theirs ("Stopping heartbeat marks, and going back").

## Requests that do not stream

Step 17 (`docs/design/fast-admission-not-streaming.md`): a leased
`chat.completions` or `responses` request that does not stream has its
candidates' prices frozen on its row and is marked, so its settle is recorded as a
marked stream's is ("Marking settles"), and later the edge answers it too
("Answering settles"). Three settings do it, one after the other (section 5 of the
design):

1. `TR_FASTPATH_NOT_STREAMING_PERCENT`, in `scripts/deploy/fastpath_lists.sh`: the
   share of the workspaces whose requests that do not stream are marked so. The
   edge leaves their settles to Python, and compares each of a marked one that has
   a ticket. One request in a hundred has its prices frozen and no mark: the edge does
   not compare it, and the auditor's comparer still does. Nor does the edge compare a
   settle on the older wire.
2. `TR_ASYNC_SETTLE_IMAGE_INPUT`, added to `ENV_VARS` in
   `scripts/deploy/rollout.sh` once every workspace is marked so (it is absent
   there today and defaults to `false`): a chat or responses request with an image
   can get a ticket, marked or not, as one without an image can. What keeps a ticket
   from that one, a replay, say, keeps it from this one too. A ticket that
   says the request is eligible lets its settle come as `async-v1`, and most then do;
   one that says it is not (the settle drain's health was unknown at admission, say)
   does not. A settle that comes so goes the way of any other of its
   kind: a marked stream's is answered by the edge at once, as step 11 has it, that of a
   marked request that does not stream is compared, and that of an unmarked one (its
   workspace has no lease, say) is Python's to write, in more commits than on the older
   wire. One that comes on the older wire is Python's as before.
3. `TR_FASTPATH_EDGE_SETTLE_NOT_STREAMING`, in `scripts/deploy/rollout.sh`: the
   edge answers them.

**Before the first size**, all of these hold:

1. Step 11's last size, every workspace, is closed off ("Answering settles"), and
   no size of another step is under way: a difference is to have one cause. Step
   15's alone may be, by "Beside step 17" in "Claude-style requests (/v1/messages)".
2. The corpus, the calendar and the faults have passed on the releases that run,
   and each shape signature that production counted has its case, by 1 of
   "Answering settles".
3. Every node runs a release that reads all three members from the edge policy
   (`fastpath_not_streaming_percent`, `fastpath_edge_settle_not_streaming` and
   `image_input`), by steps 3 and 4 of "Taking a pinned release", and the pin is
   one. With the pin in place of `HEAD`, this names `edgepolicy.go` and exits 0:

   ```bash
   git grep -l --all-match -e 'json:"fastpath_not_streaming_percent[,"]' -e 'json:"fastpath_edge_settle_not_streaming[,"]' -e 'json:"image_input[,"]' HEAD -- fastpath/internal/routingsnapshot/edgepolicy.go
   ```

   A node of an older release refuses a policy with a member that it does not know,
   and answers nobody once the policy that it holds has expired.
4. Every router has the settings, all off, and the marks of step 8 and the answers
   of step 11 at every workspace. No router is read-only. The settle drain, whose
   deploy comes last, is of a release with the settings too: it settles some of
   these rows, and counts their hundredth.

   ```bash
   (set -o pipefail
   for at in trusted-router/us-central1 trusted-router/us-east4 trusted-router/europe-west4 \
     trusted-router/southamerica-east1 trusted-router-settle-drain/us-central1; do
     rev=$(gcloud run services describe "${at%/*}" --region="${at#*/}" --project=quill-cloud-proxy \
       --format=json | python3 scripts/deploy/resolve_active_revision.py) || exit 1
     said=$(gcloud run revisions describe "$rev" --region="${at#*/}" --project=quill-cloud-proxy \
       --format=json | python3 -c 'import json,sys; env=json.load(sys.stdin)["spec"]["containers"][0]["env"]; print([[v.get("value", v.get("valueFrom")) for v in env if v["name"].upper() == n] for n in ("TR_READ_ONLY", "TR_FASTPATH_SETTLE_MARK_PERCENT", "TR_FASTPATH_EDGE_SETTLE_PERCENT", "TR_FASTPATH_NOT_STREAMING_PERCENT", "TR_FASTPATH_EDGE_SETTLE_NOT_STREAMING", "TR_ASYNC_SETTLE_IMAGE_INPUT")])') || exit 1
     echo "$at $rev $said"
   done) || exit 1
   ```

   It exits 0. Each of the four regions prints
   `[[], ['100'], ['100'], ['0'], ['false'], []]`, or
   `[[], ['100'], ['100'], ['0'], ['false'], ['false']]` where images were on before
   and were turned off again. The settle drain, which has neither of the edge's two and
   gives no ticket, prints `[[], ['100'], [], ['0'], [], []]`. A revision that names the
   percent is of a release that has the settings. After a size's deploy the size stands
   in the percent's place, in all five lines. The drain's deploy does nothing
   while its region is held, so its own line says whether it came. The revisions
   before these have drained away, the drain's above all, which works without
   requests: save this five-service loop's output to `serving.txt`, note `DEPLOYED`
   as when the last deploy ended, and run the Cloud Monitoring `instance_count`
   query and `instances_left.py` check from step 6 of "Stopping, and going back" of
   "Marking settles" with `serving.txt` and `$DEPLOYED` until it exits 0 with
   nothing `left`. Then, in place of the older loop at the end of step 6, run this
   section's five-service loop once more into `serving-after.txt`, and verify that
   `cmp serving.txt serving-after.txt` prints nothing and that each line is one of
   those above (if a deploy ran in between, run the gate again from the new lines).
   One of an older release cannot read such a row.
5. `tr_lease_quarantine` is read whole and its entries are written down, by step 5
   of "Marking settles".

**Then the sizes**: a tenth (`10`), and then all (`100`), with a half (`50`)
between them when the tenth has too few, each by a change of
`TR_FASTPATH_NOT_STREAMING_PERCENT` in `scripts/deploy/fastpath_lists.sh` and its
deploy to every region. Each has a window of its own, four hours or more of the
standing comparison, and none begins before the window of the one before it is
closed off. When a size starts and may end, S and E, and when to stop at once are
as "Answering settles" has them, with the list "While any row is marked" of
"Marking settles" beside them. A tenth with too few follows section 8.1 of
`docs/design/fast-admission-terminals.md` ("The standing comparison"): after a
whole day (24 hours or more), `--tenth` accepts a hundred or more non-streaming
settles compared (`served`) and asks nothing of the hundredth, and the next size is
then a half (`50`) rather than all (`100`), read without `--tenth`.

**A tenth that gets next to none** of the step's requests may give its place to a
quarter (`25`), when the owner says so (section 8.1 too). The quarter is no lower bar: it
is read as any size, and all (`100`) comes next. Three windows are closed off then, each
by these of the numbered items of "A size is closed off", below:

| Window | S | E | Items | 2's command also takes | 3's `windows` also takes | 4's command also takes | 4's `--short` |
|---|---|---|---|---|---|---|---|
| tenth | the tenth's S | the tenth's E | 1, 2, 3, 4, 5 | `--quiet-tenth` | | `--need 0` | `0` |
| between | the tenth's E | the quarter's S | 3 | | `--may-be-empty` | | |
| quarter | the quarter's S | the quarter's E | 1, 2, 3, 4, 5 | | | | `python_short` |

The tenth's E is twelve hours or more after its S, and before the change merges. With what
the table adds, the tenth is asked for no numbers, and both commands still have to exit 0:
nothing that stops a size is in its window, the step's own settles came to fewer than fifty
a day and than a hundred in all, no settle ended in any way but the usual few (`not_quiet`
names one that did), no process was ended by force, and no time is without a report in
`held.txt`. Its `--short` stays 0 whatever 3 printed, since none of the hundredth is asked
for. A tenth that has more goes on to its hundred. The time between is asked for no number
either: it may have no full record that was timed, and everything else that 3 asks still
has to hold.

The edge counts a settle as the step's only when it is marked and has a ticket, so none of
this says whether every request that should be is. That is as with any first size, and one
that does not get its thousand is not closed off, but for this:

**A quarter with few tickets.** A request with an image gets no ticket before "Then
images", below, so the edge compares nothing of its settle, marked or not. A quarter that has
mostly such requests stays short of its thousand however long it runs. The nodes count
them as `unasked.false_only.input_modalities` in `tickets`
(`docs/runbooks/fastpath-terminal-counts.md`), those of every workspace together. When the
owner says so (section 8.1 too), all (`100`) comes next without the thousand. Both sizes
are closed off by the numbered items of "A size is closed off", below, and by this:

| Window | Items | 2's command also takes | 3's `windows` also takes | 4's command also takes | 4's `--short` |
|---|---|---|---|---|---|
| quarter with few tickets | 1, 2, 3, 4, 5 | `--few-tickets` | | | `python_short` |
| all after it | 1, 2, 3, 4, 5 | | | | `python_short` |

For the quarter 2 then asks for no thousand of the step's. It holds everything else that it
holds of a size, and also that the edge compared some settle, a stream's or another's, that
none ended in any way but the usual few (`not_quiet` names one that did), and that no
process was ended by force. The ten that 4 asks for are counted with a ticket or without,
and show that the step had about a thousand requests. All needs its own thousand, before
"Then images" and before "Then the answers".

**A size is closed off** a quarter of an hour or more after E:

1. Take `settles.log`, `passes.log`, `nodes.txt` and `served.txt` by the reads of
   "Raising the settle route weight", step 5, with this window's times, and hold
   each to its limit as there.
2. Read them as a size of the settles that do not stream:

   ```bash
   python3 scripts/fastpath/comparison_day.py --of settle --size --not-streaming compared \
     --start 2026-12-28T14:00:00Z --end 2026-12-28T18:00:00Z \
     --served served.txt --passes passes.log --apart apart.txt settles.log
   ```

   with S and E in place of the times, and with `--tenth` for a tenth with too few
   alone (after a day or more). It holds every settle, streams too, to what
   "Answering settles" asks of a size, and of those that do not stream it asks that
   a thousand or more were compared (`served`), or a hundred or more after a day or
   more with `--tenth` (section 8.1 of `docs/design/fast-admission-terminals.md`,
   "The standing comparison"), and that the edge answered none and asked no owner
   of one: a `not_streaming.answered` or `not_streaming.asked.<reason>` in `wrong`
   is an edge that does what its setting is still to allow, and stops the size.
   What the command does not hold is held here by hand, as in 3 of "Answering
   settles": in what it printed, the `asked.<reason>` of `ends` together are no more
   than one in a hundred of its `answered`, streams and all.
3. The window's records are closed off by steps 1, 2, 3, 4 of "Closing off a day, or a
   size", with this S and E and, in the third, `--size-end` with E in place
   of `--day-end`, as "Answering settles" has it. No count of the marked rows is
   taken: where a number is asked, 2 has shown it, of marked settles that do not stream (a
   thousand, or a hundred after a day with `--tenth`).
4. The hundredth had ten, compared. It is step 17's own, so it is read as the fourth
   number of "A size has its numbers" is, in "Marking settles", from `held.txt`
   taken by that read, with `--not-streaming`:

   ```bash
   python3 scripts/fastpath/close_off.py held-back --not-streaming --from 2026-12-28T14:00:00Z \
     --to 2026-12-28T18:00:00Z --short 0 held.txt
   ```

   with S and E in place of the times, and the `python_short` that 3 printed in place
   of the 0. A reporting gap fault (`says nothing from` or `no process reports from`)
   fails the size and is handled as there: inspect the service's Cloud Run logs for
   the cause and choose a new window after the gap. Of a tenth with too few nothing
   is asked here, and this read is left out.
5. `tr_lease_quarantine` is read whole again, and has no entry but those whose cause
   is mended and written down.

**Then images**, once every workspace is marked (`TR_FASTPATH_NOT_STREAMING_PERCENT="100"`)
and that size is closed off, and before the answers (section 5 of the design: a
settle with a ticket that is not marked costs Python more commits than one on the
older wire, and a marked one costs none either way). `TR_ASYNC_SETTLE_IMAGE_INPUT`
defaults to `false`, and has no line in `scripts/deploy/rollout.sh` until now, unless
images were on before and that line says `false`. Give `ENV_VARS` in
`scripts/deploy/rollout.sh` this exact line, in place of the one that it has, or else
beside `"TR_ASYNC_SETTLE_DECIDE_ROUTE=true"`, and give `tests/test_fastpath_lists.py`
its value, both in one change, and deploy every region. There may be
one such line, not two. CI takes it only with
the percent at `100` and a pinned release that reads `image_input`
(`tests/test_edge_policy_new_members.py`):

```text
  "TR_ASYNC_SETTLE_IMAGE_INPUT=true"
```

Check that it is live by the five-service look above: each of the four routers prints
`[[], ['100'], ['100'], ['100'], ['false'], ['true']]`, and the settle drain, which
does not admit requests and does not copy it,
`[[], ['100'], [], ['100'], [], []]`. Then verify that every
node has logged `fastpath edge policy: poll status=200 outcome=installed` with an
`issued_at` later than the end of the last region's deploy, so the edge carries
`async_settle.image_input` too. From then on the settles of requests with an image go as
2 at the top of this section has them. Watch the alerts of
"Answering settles" and "While any row is marked" before moving on to the answers.

To turn images back off on their own, make the images stop ("To stop", below). Tickets
already issued keep settling; new requests with an image settle on the older wire.

**Then the answers**, once every workspace is marked so, that size is closed off,
and images are live above: `TR_FASTPATH_EDGE_SETTLE_NOT_STREAMING` goes to `true`,
in `scripts/deploy/rollout.sh` and where `tests/test_fastpath_lists.py` has it, both
in one change, and its deploy to every region. It has one size, every workspace, so
nothing here is of a tenth, and is closed off as the sizes above are, with two
differences. The logs are read with `--not-streaming answered`, which asks for a
thousand that the edge answered (`served`) and ten of the hundredth that it only
compared (`held_back_compared`):

```bash
python3 scripts/fastpath/comparison_day.py --of settle --size --not-streaming answered \
  --start 2026-12-30T14:00:00Z --end 2026-12-30T18:00:00Z \
  --served served.txt --passes passes.log --apart apart.txt settles.log
```

A `compared_beside_the_hundredth` in `wrong` is of settles of these that the edge
compared though they are not of the hundredth, by its own count of those that are
(`held_back.same` in `not_streaming_ends`): some router or node still has the setting
off, and the window begins again, with a new S, once none has. Those of
`/v1/messages`, which step 15 answers or not by a setting of its own, are not in it. And in what it printed, the
`asked.<reason>` of `not_streaming_ends` together are no more than one in a hundred of
its `answered`.

**To stop**, choose the stop for the fault. Each is one change and its deploy to every
region. The five-service look above then shows, of each of the four routers, what this
table has:

| Stop | For a fault in | Made by | `TR_FASTPATH_EDGE_SETTLE_PERCENT` | `TR_FASTPATH_NOT_STREAMING_PERCENT` | `TR_FASTPATH_EDGE_SETTLE_NOT_STREAMING` | `TR_ASYNC_SETTLE_IMAGE_INPUT` |
|---|---|---|---|---|---|---|
| images | the tickets of requests with an image | this section | as it was | as it was | as it was | `['false']`, or `[]` with its line out |
| answers | the edge's answers to requests that do not stream | this section | as it was | as it was | `['false']` | as it was |
| full | the marks, or what reads them | this section | as it was | `['0']` | `['false']` | `['false']`, or `[]` with its line out |
| step 11's | the edge's answers to streams, with an image or without | "To stop" in "Answering settles" | `['0']` | as it was | `['false']` | as it was |

The other places of a line are as they were before the stop too, whatever was stopped
earlier. The settle drain's line has the routers' `TR_FASTPATH_NOT_STREAMING_PERCENT`,
and is otherwise as it was.

In a stop of this section each setting goes to its value in the file that 1 to 3 at the
top name for it, the answers' and the images' also where `tests/test_fastpath_lists.py`
has it. With its line out: taken out of `ENV_VARS`, and there an empty list. No deploy
may have images on with the marks off (section 5 of the design), and CI refuses one: if
a full stop has to be more than one deploy, images go off first.

A deploy whose billing gate rolls it back, since the edge itself answers with a 5xx,
is no stop: then the settle route goes to weight `0` first ("The way back" of
"Raising the settle route weight", step 1). A stop is never the size before.

A stop has come once every node has installed a policy from after the last region's
deploy, as for S, or, for a node that does not say so, two minutes after that deploy,
when the policy that it holds has expired. After the images stop no new request with an
image gets a ticket. After each of the other three Python answers every settle of a
request that does not stream; after the full one no new one of these is marked either,
and after step 11's Python answers every settle of a stream as well. Nothing else moves: a row keeps the mark and the prices that it was admitted
with, and its auditor writes it.

**The releases do not go back.** There are two floors:

| Floor | Of | From | To | Before an older release is deployed or pinned, this exits 0 with that release in place of `HEAD` |
|---|---|---|---|---|
| 1. The rows | every router, every node and the settle drain | the first deploy with `TR_FASTPATH_NOT_STREAMING_PERCENT` above `0` | no end | the command of 1 below |
| 2. The policy | every node | the first deploy with any one of this step's three settings on | the full stop with its look, and then in the log of every node `outcome=installed` with an `issued_at` later than the end of that stop's last deploy | the command of 3 of "Before the first size" |

A release for which it does not is neither deployed, nor pinned for a node ("Pinning a
release"), between a floor's From and its To.

1. The release reads this step's rows, whose prices have the reason
   `leased_not_streaming`. One that does not cannot settle such a row. Most rows go some
   thirty days after they ended, but one that waits for a dead intent or a quarantined
   settle has no such end (section 7 of the design), so no day comes by itself on
   which a release from before them could. A router from before #4050 reads them but
   for one: an unmarked request of several candidates, whose settle comes on the older
   wire after its route was held. It waits there for a heartbeat, which one that does
   not stream never has, and the settle is answered 503. This exits 0 for a release
   that holds #4050, and so reads them all:

   ```bash
   git merge-base --is-ancestor c0505f352e8698b284cef81f134d6a1139d0e1bc HEAD
   ```

2. The release reads the members of the policy that these settings publish. The first
   change of the design's section 5 reads the rows and not yet all of the members, so a
   node of it refuses the whole policy, and answers nobody. A stop of the settles'
   answers, or of the heartbeats', leaves this step's percent on, and so this floor.

A fault in what reads the rows is mended by a newer release. Step 15 has two floors of
the same kind, by its own rows and settings: "Stopping and release floors" in
"Claude-style requests (/v1/messages)".

## Claude-style requests (/v1/messages)

Step 15 (`docs/design/fast-admission-messages.md`): a leased `/v1/messages`
request, whether it streams or not, has its candidates' prices frozen on its row
with reason `leased_messages` and is marked `settle`, never `settle,hb`. The
lease is told `Stream` false and no `Ceiling`, and the edge gives a ticket with a
request that it leases when the gateway asks for one (`X-TR-Settlement-Mode`). One
that Python leases itself, since the edge passed it on, is frozen and marked too and
gets no ticket, as with chat: it settles on the older wire and is in none of the
edge's counts. Only a workspace on the operator's overlap list
(`TR_ASYNC_SETTLE_FASTPATH_OVERLAP_WORKSPACES`) gets tickets with those too. Two
settings do it, one after the other (section 5 of the design):

1. `TR_FASTPATH_MESSAGES_PERCENT`, in `scripts/deploy/fastpath_lists.sh`: the
   share of workspaces at step 15 whose leased `/v1/messages` requests freeze
   their prices and are marked (all but step 15's hundredth), and get tickets
   from the edge. Requires
   `TR_FASTPATH_SETTLE_MARK_PERCENT="100"`. Copied by the settle drain worker.
2. `TR_FASTPATH_EDGE_SETTLE_MESSAGES`, in `scripts/deploy/rollout.sh`: the edge
   answers their marked settles, streams and non-streams alike. Requires
   `TR_FASTPATH_EDGE_SETTLES=true` and `TR_FASTPATH_EDGE_SETTLE_PERCENT=100`.

Everything else follows "Requests that do not stream" above, with these
differences:

- **Images stay as they are.** Images on `/v1/messages` follow
  `TR_ASYNC_SETTLE_IMAGE_INPUT`, the one setting for all three routes. It is step
  17's to turn on, and no size of step 15 waits for it or changes it. So the
  five-service look, before the first size and after every deploy of step 15, wants
  in each router's last place what step 17 has it at by then: `[]` or `['false']`
  before "Then images", `['true']` from then on, and what "To stop" has for it after
  a stop of the images. The settle drain shows `[]` there throughout. "Then images"
  is no part of step 15, and "images are live" no condition of its answers: while
  they are off, a request with an image settles on the older wire.
- **Beside step 17.** A percent of step 15 and one of step 17 may change in one
  release, or either while the other's size is under way. A difference still has one
  cause: it names its authorization, whose row says `leased_messages` or
  `leased_not_streaming`, and each step's comparisons and its hundredth are counted
  apart. Two that change in one release have the same S, and their first reads the
  same E: the settles are taken once and read twice, with `--messages` and with
  `--not-streaming`. Do both reads before either size is closed off. Each holds every
  settle's comparison, so a difference in either's blocks both. But only the read of a
  step finds an end of its own that is not allowed yet (an `answered` or an
  `asked.<reason>`), and one found blocks both too. Each has numbers of its own: a
  thousand, which "A quarter with few tickets" is not asked for, and ten of the
  hundredth. One that is short of what its size is asked for holds back its own next
  size and not the other's. It alone
  gets a later E then, and is read again with its own flag alone. The one that was
  closed off keeps the E that it had: by the later one it may be at its next size,
  whose ends its earlier read would take for wrong. A fault stops the step that its
  row names, and both when its cause is in what they share or is not known yet.
- **Gateway tickets.** The gateway asks for tickets on `/v1/messages` with
  `X-TR-Settlement-Mode: async-v1`. That release may go out before or after the
  router and node release; while the percent is `0`, authorize answers
  `async_eligible: false`.
- **Node policy check.** Before raising either setting, verify that every node
  and the pinned release read `fastpath_messages_percent` and
  `fastpath_edge_settle_messages` in
  `fastpath/internal/routingsnapshot/edgepolicy.go`:

  ```bash
  git grep -l --all-match -e 'json:"fastpath_messages_percent[,"]' -e 'json:"fastpath_edge_settle_messages[,"]' HEAD -- fastpath/internal/routingsnapshot/edgepolicy.go
  ```

- **Router and settle drain check.** Check `TR_FASTPATH_MESSAGES_PERCENT` and
  `TR_FASTPATH_EDGE_SETTLE_MESSAGES` in place of step 17's two settings in the
  five-service look of "Requests that do not stream".
- **Gate commands.** Each takes a flag of this step's:

  | Command | For step 17 | For step 15 |
  |---|---|---|
  | `comparison_day.py --of settle --size` | `--not-streaming` | `--messages` |
  | `close_off.py held-back` | `--not-streaming` | `--messages` |

  The first is given `compared` for the percent sizes and `answered` for the edge
  answer size, as there. The edge counts these settles in `messages={...}` (never in
  `not_streaming={...}`), and Python counts step 15's hundredth as `step=15`. In
  `comparison_day.py` output, check `messages_ends` and `wrong` (`messages.answered`,
  `messages.asked.<reason>`, `compared_beside_the_hundredth`).
- **Stopping and release floors.** Stopping sets
  `TR_FASTPATH_EDGE_SETTLE_MESSAGES=false` in `scripts/deploy/rollout.sh` and in
  `tests/test_fastpath_lists.py`, and, for a fault in the marks or in what reads
  them, `TR_FASTPATH_MESSAGES_PERCENT="0"` in
  `scripts/deploy/fastpath_lists.sh` in the same change. The stop of step 11
  ("To stop" in "Answering settles") takes the first off too, and leaves the
  percent. Once
  `TR_FASTPATH_MESSAGES_PERCENT` has been above `0`, neither routers, nodes nor
  the settle drain go back below a release that reads `leased_messages`:

  ```bash
  git grep -qw leased_messages HEAD -- src/trusted_router/stage_d.py \
    && git grep -qw leased_messages HEAD -- fastpath/internal/gwauth/stage_d.go
  ```

  While either setting is on, no node goes back below a release that passes the
  policy check above.

## Holds: the backfill, the arm, the pause and rolling back below them

`docs/design/fast-admission-widening.md` §5.6 (PR 4). The enabler (PR 6)
must never turn on a workspace someone stopped, so every stop but its own
holds what it stops, in `tr_fastpath_workspace_hold`, in the switch's
transaction, and the enabler reads the holds before each write. Until PR 6
is deployed nothing reads them, and every command below is safe to run,
once the tables exist: on a database without them every stop of this
release fails outright ("Taking a pinned release" says how to check, and
`fastpath-turn-off.md`, "When disable fails", what still works).

What writes and removes them:

| Command | Writes | Removes |
|---|---|---|
| `fastpathctl disable WS` | WS's hold, reason `operator` | |
| a `fastpathwatch` trip | the stage workspace's hold, reason `watch`, with the ceilings that tripped as its `detail` | |
| `fastpathctl disable-all` | the fleet hold `*` (kept if there) and a `tr_fastpath_kill` row whose time is its printed `at`, the `changed_at` of every row it turned off | |
| `fastpathctl hold-backfill` | a hold, reason `backfill`, for every row off with none | |
| `fastpathctl enabler pause` | `#pause`, at its commit (insert only: a second pause keeps the first's time) | |
| `fastpathctl enabler arm` | `#armed` | |
| `fastpathctl enabler resume` | a hold, reason `paused`, for every row off since the pause with none, but a kill's | `#pause` |
| `fastpathctl enable WS` | | WS's hold |
| `fastpathctl release WS` | | WS's hold, leaving it off |
| `fastpathctl release-stamped TS -yes` | | the `paused` holds of rows whose `changed_at` is TS |
| `fastpathctl release-all` | | `*` and every kill row |

Nothing removes `#armed`. `enable` and `release` take a workspace's id
alone, so never `*`, `#pause` or `#armed`. `fastpathctl holds` reads it
all, read only: the three rows, the kills, the holds by reason, the rows
enabled with a hold of their own, and `unheld_disabled`, every row off
with no hold of its own, `under_kill` when its `changed_at` is a kill's
and `other` when not; it exits 0 when there is no such row and 3 while
there is. That exit is a gate only before the arm: once the enabler
applies, its own disables (balance, debt, latch, rank) hold nothing by
design, so `other` stays above zero and `holds` exits 3 in the ordinary
course (design §5.4); after a resume, read resume's printed window
instead. Every refusal below (exit 2) prints its answer first and writes
nothing.

### Before WS1, and at WS2's entry

The migration job (`scripts/deploy/migrate_fastpath.sh`) creates the two
tables, empty; the holds rows disabled before PR 4 need are data, which
the job never writes.

If a kill stands (`holds` shows `fleet_hold` and `kills`), decide first
what it should leave off: `hold-backfill` holds the kill's rows like any
other unheld row, reason `backfill`, and `release-all` afterwards would no
longer bring them back. So `disable` what should stay off, run
`release-all` (and turn back on, with `enable`, what the kill should not
have stopped), and only then `hold-backfill`.

So, from a node, once the job has run:

1. Before WS1: `fastpathctl -database $DB hold-backfill`, then
   `fastpathctl -database $DB holds`, which must exit 0. A row disabled by
   an older `disable` (the P1 runbook's "Way back" is one) is now held,
   reason `backfill`, so the include list's exemption from the rank cannot
   bring it back.
2. WS2's entry, in this order:
   1. Every node's release, and so every `fastpathctl` and `fastpathwatch`
      in use, carries PR 4, checked as "Taking a pinned release" says
      (they reach operators only through the release bucket). An older
      `disable`, `disable-all` or watch trip writes no hold, and the
      enabler would turn those workspaces on again.
   2. `hold-backfill` again: it holds any stop an older node made since
      WS1's run, and is idempotent.
   3. A dry-run report of the enabler's (PR 6) taken after it with
      `unheld_disabled` zero, and `fastpathctl holds` exiting 0, which
      reads the same count.
   4. `fastpathctl -database $DB enabler arm`, which checks the same
      itself, in one transaction with its insert: exit 0 once armed (and
      again, `already`), exit 2 listing every row off with no hold of its
      own. Hold each (`hold-backfill`, or `disable`) and arm again.

After the arm `hold-backfill` refuses (exit 2): rows off with no hold then
include the enabler's own disables (balance, debt, latch, rank), which it
would wrongly hold. To hand a stopped workspace back to the enabler, use
`fastpathctl release WS`: the hold goes, and the next run turns it on if
it is eligible.

### Pausing

`fastpathctl enabler pause` stops every enabler write and leaves the
allow-list as it is: the way to stop the enabler without a kill or a
deploy. Under the pause, `release`, `release-all` and `release-stamped
-yes` refuse (exit 2, "resume first"): a row released in the pause would
be held again by resume's backfill, and kill rows released before the
resume would leave it nothing to tell a kill's rows by.

`fastpathctl enabler resume` removes the pause only in the same
transaction as its backfill. It exits:

- 0, printing its window `[from, until)`, from the pause to its own commit,
  `held` (with `held_workspaces`), `under_kill` and `already_held`. Every
  row it held, reason `paused`, is a stop made during the pause that wrote
  no hold. Read this output, not the report's fleet-wide `other`, which
  also counts the enabler's own disables from before the pause.
- 2 while any row is enabled with a hold of its own, which it lists in
  `enabled_and_held`: an older `enable` leaves one, which the enabler
  would read as held and turn off. Resolve each with PR 4's `enable`
  (clears the hold) or `disable` (keeps it), then resume.
- 3 when there is no pause.

### Rolling back below PR 4

Once the release that writes `lease_id` has run on any node, never pin
any Go node below the retirement guard release (`6cca24c2e`), which is
past PR 4 ("Taking a pinned release"): this pre-PR 4 rollback applies
only before any `lease_id` writer has run.

1. Before any node or `fastpathctl` goes back to a release without PR 4,
   while PR 4's binary is still in hand: `fastpathctl -database $DB
   enabler pause`. Setting the enabler's mode to `off` is not enough: it
   leaves no time to backfill from.
2. The enabler stays paused until every node is on PR 4 again. Meanwhile
   operators use the older binary's `enable` and `disable`, which neither
   read nor write holds, and the way back from a kill during the rollback
   is the older `enable` for each workspace to bring back.
3. Once every node is on PR 4 again: `enabler resume`, resolving any row
   it lists (above).
4. If a kill was made in the pause:
   - **By PR 4's `disable-all`** (`*` and a kill row exist; `holds` shows
     them): resume left its rows to the kill (`under_kill`). Before
     `release-all`, `disable` with PR 4, which holds, every kill-stopped
     row that should stay off; then `release-all`, after which the
     enabler's next run turns on every kill-stopped row still off that is
     eligible and unheld. A row an operator stopped before the kill, in
     the pause, keeps its own `changed_at` and was held by resume, so it
     stays off.
   - **By an older `disable-all`**: no `*` and no kill row, so resume held
     its rows one by one, reason `paused`, and they stay off through
     `release-all`. To bring them all back, with TS the older
     `disable-all`'s printed `at`:

     ```bash
     /opt/fastpath/fastpathctl -database $DB release-stamped TS
     /opt/fastpath/fastpathctl -database $DB release-stamped TS -yes
     ```

     The first prints `holds`, `workspaces` and `workspace_ids` and writes
     nothing; the second releases exactly those (exit 3 when there are
     none). A hold of any other reason, or on a row of another stamp,
     stays. One at a time, `release WS` or `enable WS`.
5. Under a pause the order is always `enabler resume`, then `release-all`.

The hold tables are schema and stay through a rollback; an older binary
does not read or write them.

## Writing `lease_id` on leased rows: the release order

`docs/design/fast-admission-terminals.md` section 4.1 (step 4). The release
that writes `lease_id` on leased authorization rows and checks `tr_lease`
(`retire_at` and `admit_floor`) in the admitting transaction has a strict
release and rollback order:

1. **The retirement guard release everywhere first.** Before any node runs
   this release, every node that can retire a lease (every auditor and every
   node whose close or last-pack path retires leases) must already be running
   the retirement guard release (`6cca24c2e` or later). Verify every node as
   "Taking a pinned release" checks it: `/opt/fastpath/release` at or past
   `6cca24c2e`, and `sha256sum` of the running process's binary
   (`/proc/$(systemctl show fastpath -p MainPID --value)/exe`) equal to the
   installed `/opt/fastpath/fastpath`. An older retiring node does not check
   `tr_gateway_authorization_by_lease`, so it can retire a lease after a
   guarded insert commits a row naming it; section 4.1's later backfill
   repairs only rows missing `lease_id`, so a row already carrying `lease_id`
   under a prematurely retired lease escapes that repair.
2. **Router deployment and activation.** The router side deploys with the
   control plane in any order relative to step 1: while every front door is
   on an older release (which omits `Lease` from `/v1/authorize`), Python
   writes NULL `lease_id` and issues no `tr_lease` read, keeping today's
   exact SQL trace. An upgraded front door always opens the owner's sealed
   envelope and answers with `Lease` (answering `failed` if `OpenWith`
   fails, never `admitted` without `Lease`), so the first node pinned to this
   release turns on both writers at once (the edge's insert and Python's
   leased admission).
3. **Load generator pin.** Go front door clients (`frontdoor.Gateway`, used
   by the load generator) decode `/v1/authorize` answers with
   `DisallowUnknownFields`, so an older Go client rejects `Lease`. The load
   generator takes the same release pin as the nodes.
4. **Never roll Go back below the guard release, and separate this release's
   immediate rollback from the later step 4 way back.** Once this release has
   run on any node, never pin any Go node below `6cca24c2e` (this floor
   overrides older rollback targets named elsewhere in this runbook,
   including `ffb606338`, a release before #2903, a release before the
   publish-wait change, and any release below PR 4).
   - **Immediate rollback of this writer release** (before the later step 4
     full-heartbeat readers, full-heartbeat writers, and reaper releases have
     run): rolling Go back to the guard release `6cca24c2e` stops new
     `lease_id` writes while keeping the retirement guards, the retirement
     sweep, the columns, and the indexes active for rows already written with
     `lease_id`. Rolling forward again repeats the wait for old writers and
     the final backfill.
   - **Later step 4 rollback sequence** (once the later full-heartbeat
     releases or the reaper release of step 4 have run;
     `docs/design/fast-admission-terminals.md` section 4.4, section 5.2
     item 1, and section 8, step 4): first, roll back the reaper and the
     mark's writers on the router (the reaper, a settle first, both refund
     wires and the refund drain, together) before any Go rollback. Go's
     `lease_id` writers and heartbeat/snapshot answers stay until those
     router writers have gone back. Next, roll back the router's heartbeat
     senders before their Go writers. Roll each Go and router release back
     only to the one before it, never further, keeping readers that accept
     the newer records: do not roll Go back to `6cca24c2e` once newer
     full-heartbeat records exist, because `6cca24c2e` predates the
     full-heartbeat readers and its decoder
     (`fastpath/internal/record/record.go`, `Decode`) uses
     `DisallowUnknownFields` and rejects unknown fields. The router never
     rolls back past its readers release (the zero-reap settle handlers stay
     until the zero-reap gate finds no marked row, and the `times` field
     stays). Rolling forward again repeats the wait for old writers and the
     final backfill, and repeats the wait for older streams (admitted before
     the router sent the heartbeat fields) before the reaper changes.
5. **Next steps are separate.** Verifying that no old admitting node or old
   router revision serves traffic for the wait window and running the final
   backfill of open rows missing `lease_id` are the next steps of
   `docs/design/fast-admission-terminals.md` section 4.1, not this release's.

## Backfilling `lease_id` and running the lease census

`docs/design/fast-admission-terminals.md` section 4.1 covers the remaining
steps after both writers (the edge and the router) are live. Run them in order:

1. Confirm no old `lease_id` writer remains (the old-writer wait).
2. Run `fastpathctl lease-id-backfill -yes` until it exits `0` (clean) to fill
   `lease_id` on pre-writer open rows.
3. Only after that applied backfill pass exits `0`, ask
   `fastpathctl lease-census` (for envelope key rotation and, once its router
   release is live, for step 4's wait for older streams).

The reaper change requires **both** an applied `fastpathctl lease-id-backfill -yes`
pass exiting `0` **and** an applied `fastpathctl lease-census -yes` pass
exiting `0` (using step 4's heartbeat-fields `T` defined below), never one or
the other.

The fast path node service account (`tr-fastpath-node`, `infra/fastpath.tf`)
already holds `roles/secretmanager.secretAccessor` on `fastpath-envelope-key`
and reads and writes rows of `trusted-router`, so no new secret or IAM
role is required. Before running the commands on a node, confirm the node has
taken a pinned release whose `/opt/fastpath/fastpathctl` includes
`lease-id-backfill` and `lease-census` ("Taking a pinned release").

### 1. The old-writer wait

Confirm that every serving Cloud Run control-plane revision and every admitting
fast path node is at or past the `lease_id` writer commit, and that no older
Cloud Run revision has served a request for an hour. The fleet audit checks
accounting, not releases, so it is not this check.

1. **Record `STOPPED_AT`.** After the `lease_id` writer rollout puts every
   region on a revision at or past `WRITER_COMMIT_SHA` and the serving-revision
   listing shows no old-writer revision (and, after an exit `4` from
   `lease-id-backfill`, once the newly found old writer has been stopped),
   record that UTC RFC 3339 timestamp ending in uppercase `Z` as `STOPPED_AT`:

   ```bash
   date -u +%Y-%m-%dT%H:%M:%SZ
   ```

   Wait until at least 1 hour and 5 minutes after `STOPPED_AT` (1 hour for the
   observation window plus the 5-minute Monitoring aging margin below) so the
   observation window starts at or after `STOPPED_AT`. Do **not** reuse an
   earlier `STOPPED_AT` after an exit `4` or after **any** incomplete
   `lease-id-backfill` pass (interrupted, killed, failed, exited with anything
   other than `0` or `4`, or whose output was lost): verify again that no old
   writer serves, record a **new** `STOPPED_AT` (now), and run the full wait
   from it (see "Recovering after an incomplete pass" below).

2. **Active Cloud Run revisions, aged 1-hour Monitoring query anchored to
   `STOPPED_AT`, and post-window re-check.** Use the deploy's active-revision
   reader (`scripts/deploy/_active_revision.sh`), which insists on a single
   100%-traffic revision per region and reads `TR_RELEASE` and
   `TR_SOURCE_REVISION` directly from that revision (not from
   `latestCreatedRevisionName` or `latestReadyRevisionName`). Then query
   `run.googleapis.com/request_count` with `view=FULL` over a 1-hour window
   whose start time is at or after `STOPPED_AT` and whose end time is at least
   5 minutes in the past (Cloud Run records request count at request completion,
   samples it every 60 seconds, and can delay availability by up to 120 seconds,
   plus margin), grouped by location and revision name. The script refuses if
   `STOPPED_AT` is in the future, does not end in uppercase `Z`, or the window
   starts before `STOPPED_AT`. It requires GNU coreutils `timeout` (as on Cloud
   Shell), runs every `gcloud` call (access token fetch and both the pre- and
   post-window revision listings) under `timeout -k 10 60` (sending `KILL` 10
   seconds after `TERM` if a child ignores `TERM`), fetches the access token
   into a variable and fails before any query if that fails or is empty, bounds
   the Monitoring HTTP request with `--connect-timeout 10 --max-time 60`, and
   suppresses `CHECKED_AT` on any timeout or failure.
   The parser refuses incomplete or out-of-window evidence: missing or malformed
   RFC 3339 timestamps (or non-`Z` operator/window timestamps, or invalid
   numeric offset components in Monitoring responses), `START` before
   `STOPPED_AT`, a window shorter than 1 hour, `END` less than 5 minutes in the
   past, `nextPageToken`, `executionErrors`, `unreachable`, missing or empty
   `timeSeries`, missing or empty `points`, a point whose `interval` is missing,
   lacks `startTime` or `endTime`, has `startTime >= endTime` (zero-duration or
   inverted), or falls outside `[START, END]`, a series whose point intervals do
   not cover the full requested `[START, END]` window without gaps or overlaps,
   missing or malformed counts,
   counts outside signed INT64 (`0` to `9223372036854775807`), duplicate series,
   or missing positive-control traffic for the current revision (no data at all
   is a refusal, not a pass). After the query, it lists the serving revisions
   again and requires the exact same set.

   Replace `WRITER_COMMIT_SHA` with the `lease_id` writer commit hash and
   `STOPPED_AT_RFC3339_UTC` with the UTC timestamp (ending in uppercase `Z`)
   recorded above, then run from the repository root:

   ```bash
   WRITER_COMMIT=WRITER_COMMIT_SHA STOPPED_AT=STOPPED_AT_RFC3339_UTC bash <<'EOF'
   set -euo pipefail
   : "${WRITER_COMMIT:?set WRITER_COMMIT}"
   : "${STOPPED_AT:?set STOPPED_AT}"
   log() { printf '%s\n' "$*" >&2; }
   if ! command -v timeout >/dev/null 2>&1; then
     log "refusing: timeout (GNU coreutils) is required to bound external calls"
     exit 1
   fi
   PROJECT_ID=quill-cloud-proxy
   SERVICE=trusted-router
   REGIONS=(us-central1 us-east4 europe-west4 southamerica-east1)
   source scripts/deploy/_active_revision.sh
   gc() { timeout -k 10 60 gcloud --project "$PROJECT_ID" "$@"; }

   git rev-parse --verify "${WRITER_COMMIT}^{commit}" >/dev/null
   export STOPPED_AT

   BEFORE="$(mktemp)"
   AFTER="$(mktemp)"
   trap 'rm -f "$BEFORE" "$AFTER"' EXIT

   list_revs() {
     local out="$1"
     : > "$out"
     for region in "${REGIONS[@]}"; do
       local rev_json name rel src
       rev_json="$(active_revision_json "$region" false)"
       name="$(printf '%s\n' "$rev_json" | python3 -c 'import json, sys; print(json.load(sys.stdin)["metadata"]["name"])')"
       rel="$(revision_env "$rev_json" TR_RELEASE)"
       src="$(revision_env "$rev_json" TR_SOURCE_REVISION)"
       if ! git merge-base --is-ancestor "$WRITER_COMMIT" "$src"; then
         log "refusing: ${region} ${name} (${src}) is behind ${WRITER_COMMIT}"
         return 1
       fi
       printf '%s %s %s %s\n' "$region" "$name" "$rel" "$src" >> "$out"
     done
     sort -o "$out" "$out"
   }

   list_revs "$BEFORE"
   cat "$BEFORE"

   WINDOW="$(python3 -c '
   import datetime as d
   import os
   import re
   import time

   EPOCH = d.datetime(1970, 1, 1, tzinfo=d.timezone.utc)
   NS = 1_000_000_000
   UTC_TS_RE = re.compile(r"^([0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2})(?:\.([0-9]{1,9}))?Z$")

   def parse_utc_ts_ns(raw):
       if not isinstance(raw, str):
           raise SystemExit(f"refusing: non-string timestamp: {raw!r}")
       m = UTC_TS_RE.fullmatch(raw)
       if not m:
           raise SystemExit(f"refusing: malformed UTC RFC 3339 timestamp (trailing Z required): {raw!r}")
       base, frac = m.groups()
       try:
           dt = d.datetime.fromisoformat(base + "+00:00")
       except ValueError as exc:
           raise SystemExit(f"refusing: invalid UTC RFC 3339 timestamp {raw!r}: {exc}") from exc
       return ((dt - EPOCH) // d.timedelta(seconds=1)) * NS + int((frac or "").ljust(9, "0"))

   stopped_raw = os.environ.get("STOPPED_AT", "")
   stopped_ns = parse_utc_ts_ns(stopped_raw)
   if stopped_ns > time.time_ns():
       raise SystemExit("refusing: STOPPED_AT is in the future")
   end = d.datetime.now(d.timezone.utc).replace(microsecond=0) - d.timedelta(minutes=5)
   start = end - d.timedelta(hours=1)
   start_ns = ((start - EPOCH) // d.timedelta(seconds=1)) * NS
   if start_ns < stopped_ns:
       earliest_sec = (stopped_ns + NS - 1) // NS + 3900
       earliest = EPOCH + d.timedelta(seconds=earliest_sec)
       start_s = start.strftime("%Y-%m-%dT%H:%M:%SZ")
       earliest_s = earliest.strftime("%Y-%m-%dT%H:%M:%SZ")
       raise SystemExit(
           f"refusing: window start {start_s} is before "
           f"STOPPED_AT {stopped_raw}; wait until at least {earliest_s}"
       )
   print(start.strftime("%Y-%m-%dT%H:%M:%SZ"), end.strftime("%Y-%m-%dT%H:%M:%SZ"))
   ')"
   read -r START END <<<"$WINDOW"
   export START END BEFORE

   if ! ACCESS_TOKEN="$(timeout -k 10 60 gcloud auth print-access-token)"; then
     log "refusing: failed to obtain access token"
     exit 1
   fi
   case "$ACCESS_TOKEN" in
     ""|*[[:space:]]*)
       log "refusing: empty or malformed access token"
       exit 1
       ;;
   esac

   curl -fsS --connect-timeout 10 --max-time 60 -G \
     -H "Authorization: Bearer ${ACCESS_TOKEN}" \
     "https://monitoring.googleapis.com/v3/projects/${PROJECT_ID}/timeSeries" \
     --data-urlencode 'filter=resource.type = "cloud_run_revision" AND resource.labels.service_name = "trusted-router" AND metric.type = "run.googleapis.com/request_count"' \
     --data-urlencode "interval.startTime=${START}" \
     --data-urlencode "interval.endTime=${END}" \
     --data-urlencode 'view=FULL' \
     --data-urlencode 'aggregation.alignmentPeriod=3600s' \
     --data-urlencode 'aggregation.perSeriesAligner=ALIGN_SUM' \
     --data-urlencode 'aggregation.crossSeriesReducer=REDUCE_SUM' \
     --data-urlencode 'aggregation.groupByFields=resource.labels.location' \
     --data-urlencode 'aggregation.groupByFields=resource.labels.revision_name' \
     | python3 -c '
   import datetime as d
   import json
   import os
   import re
   import sys
   import time

   EPOCH = d.datetime(1970, 1, 1, tzinfo=d.timezone.utc)
   NS = 1_000_000_000
   MAX_INT64 = (1 << 63) - 1
   TS_RE = re.compile(
       r"^([0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2})(?:\.([0-9]{1,9}))?"
       r"(Z|[+-]([0-9]{2}):([0-9]{2}))$"
   )

   def parse_ts_ns(raw, require_z=False):
       if not isinstance(raw, str):
           raise SystemExit(f"refusing: non-string timestamp: {raw!r}")
       m = TS_RE.fullmatch(raw)
       if not m:
           raise SystemExit(f"refusing: malformed RFC 3339 timestamp: {raw!r}")
       base, frac, tz, off_h, off_m = m.groups()
       if require_z and tz != "Z":
           raise SystemExit(f"refusing: UTC RFC 3339 timestamp must end in Z: {raw!r}")
       if tz != "Z" and (int(off_h) > 23 or int(off_m) > 59):
           raise SystemExit(f"refusing: invalid RFC 3339 offset in {raw!r}")
       try:
           dt = d.datetime.fromisoformat(base + ("+00:00" if tz == "Z" else tz)).astimezone(d.timezone.utc)
       except ValueError as exc:
           raise SystemExit(f"refusing: invalid RFC 3339 timestamp {raw!r}: {exc}") from exc
       return ((dt - EPOCH) // d.timedelta(seconds=1)) * NS + int((frac or "").ljust(9, "0"))

   stopped_ns = parse_ts_ns(os.environ.get("STOPPED_AT", ""), require_z=True)
   start_raw = os.environ.get("START", "")
   end_raw = os.environ.get("END", "")
   start_ns = parse_ts_ns(start_raw, require_z=True)
   end_ns = parse_ts_ns(end_raw, require_z=True)
   now_ns = time.time_ns()
   if stopped_ns > now_ns:
       raise SystemExit("refusing: STOPPED_AT is in the future")
   if now_ns - end_ns < 5 * 60 * NS:
       raise SystemExit("refusing: END must be at least 5 minutes in the past")
   if end_ns - start_ns < 3600 * NS:
       raise SystemExit("refusing: window must be at least 1 hour")
   if start_ns < stopped_ns:
       raise SystemExit("refusing: START must be at or after STOPPED_AT")

   expected = {}
   with open(os.environ["BEFORE"], encoding="utf-8") as fh:
       for line in fh:
           parts = line.split()
           if len(parts) != 4:
               raise SystemExit(f"refusing: malformed revision line: {line!r}")
           region, rev, _, _ = parts
           expected[region] = rev
   required_regions = ("us-central1", "us-east4", "europe-west4")
   all_regions = (*required_regions, "southamerica-east1")
   if set(expected) != set(all_regions):
       raise SystemExit(f"refusing: expected regions {sorted(all_regions)}, got {sorted(expected)}")

   data = json.load(sys.stdin)
   if not isinstance(data, dict):
       raise SystemExit("refusing: monitoring response is not a JSON object")
   if data.get("nextPageToken"):
       raise SystemExit("refusing: response truncated (nextPageToken present)")
   exec_errors = data.get("executionErrors")
   if exec_errors:
       raise SystemExit(f"refusing: partial response (executionErrors: {exec_errors})")
   unreachable = data.get("unreachable")
   if unreachable:
       raise SystemExit(f"refusing: incomplete response (unreachable: {unreachable})")

   series = data.get("timeSeries")
   if not isinstance(series, list) or not series:
       raise SystemExit("refusing: no timeSeries returned (positive control failed)")

   counts = {}
   for ts in series:
       if not isinstance(ts, dict):
           raise SystemExit("refusing: malformed timeSeries entry")
       res = ts.get("resource")
       labels = res.get("labels") if isinstance(res, dict) else None
       if not isinstance(labels, dict):
           raise SystemExit("refusing: timeSeries missing resource.labels")
       loc = labels.get("location")
       rev = labels.get("revision_name")
       if not isinstance(loc, str) or not loc or not isinstance(rev, str) or not rev:
           raise SystemExit(f"refusing: missing location or revision_name in {labels!r}")
       points = ts.get("points")
       if not isinstance(points, list) or not points:
           raise SystemExit(f"refusing: series {(loc, rev)} has no points")
       total = 0
       intervals = []
       for p in points:
           if not isinstance(p, dict) or not isinstance(p.get("value"), dict):
               raise SystemExit(f"refusing: series {(loc, rev)} has malformed point")
           interval = p.get("interval")
           if not isinstance(interval, dict) or "startTime" not in interval or "endTime" not in interval:
               raise SystemExit(f"refusing: series {(loc, rev)} point missing interval")
           p_start = parse_ts_ns(interval["startTime"])
           p_end = parse_ts_ns(interval["endTime"])
           if p_start >= p_end or p_start < start_ns or p_end > end_ns:
               raise SystemExit(
                   f"refusing: series {(loc, rev)} point interval {interval!r} is empty or outside requested window"
               )
           intervals.append((p_start, p_end))
           val = p["value"]
           if "int64Value" not in val:
               raise SystemExit(f"refusing: series {(loc, rev)} point missing int64Value")
           raw = val["int64Value"]
           if isinstance(raw, bool):
               raise SystemExit(f"refusing: series {(loc, rev)} has boolean count")
           if isinstance(raw, int):
               n = raw
           elif isinstance(raw, str) and re.fullmatch(r"[0-9]+", raw):
               n = int(raw)
           else:
               raise SystemExit(f"refusing: series {(loc, rev)} has malformed count {raw!r}")
           if n < 0 or n > MAX_INT64:
               raise SystemExit(f"refusing: series {(loc, rev)} count outside signed INT64: {n}")
           total += n
           if total > MAX_INT64:
               raise SystemExit(f"refusing: series {(loc, rev)} total count outside signed INT64: {total}")
       covered = start_ns
       for iv_start, iv_end in sorted(intervals):
           if iv_start != covered:
               raise SystemExit(
                   f"refusing: series {(loc, rev)} point intervals do not cover requested window {start_raw}..{end_raw}"
               )
           covered = iv_end
       if covered != end_ns:
           raise SystemExit(
               f"refusing: series {(loc, rev)} point intervals do not cover requested window {start_raw}..{end_raw}"
           )
       key = (loc, rev)
       if key in counts:
           raise SystemExit(f"refusing: duplicate series for {key}")
       counts[key] = total

   for (loc, rev), total in sorted(counts.items()):
       print(f"{loc} {rev} {total}")

   missing_control = [r for r in required_regions if counts.get((r, expected[r]), 0) <= 0]
   if missing_control:
       raise SystemExit(f"refusing: current revision traffic missing in {missing_control} (positive control failed)")

   unexpected = [
       (loc, rev, total)
       for (loc, rev), total in sorted(counts.items())
       if total > 0 and expected.get(loc) != rev
   ]
   if unexpected:
       raise SystemExit(f"refusing: non-current revisions served traffic in window: {unexpected}")
   '

   list_revs "$AFTER"
   if ! diff -u "$BEFORE" "$AFTER"; then
     log "refusing: serving revisions changed during the check"
     exit 1
   fi
   echo "cloud run wait check passed for window ${START} .. ${END}"
   echo "CHECKED_AT=${END}"
   EOF
   ```

   `southamerica-east1` is a warm failover region (`scripts/deploy/_lib.sh`) so
   it may legitimately report zero traffic when idle; it is still checked for
   100% active revision identity (before and after) and against unexpected
   revisions. The three active serving regions (`us-central1`, `us-east4`,
   `europe-west4`) must each show positive traffic on their current revision as
   a positive control. If the script refuses for any reason (incomplete
   response, missing control traffic, non-current revision traffic, a window
   starting before `STOPPED_AT`, a timeout, or a revision change), resolve the
   cause, verify again that no old writer serves and record a new `STOPPED_AT`
   (now) if an old writer was stopped (or after any incomplete backfill pass),
   wait until a full aged hour starts at or after `STOPPED_AT` with only the
   current revision serving, and re-run.

3. **Every admitting and edge node's release and running binary.** List the
   fast path instances (skip `tr-fastpath-loadgen`, which does not admit):

   ```bash
   (
     set -eu
     if ! command -v timeout >/dev/null 2>&1; then
       echo "refusing: timeout (GNU coreutils) is required to bound external calls" >&2
       exit 1
     fi
     timeout -k 10 60 gcloud compute instances list --project=quill-cloud-proxy \
       --filter='name~^tr-fastpath- AND name!=tr-fastpath-loadgen' \
       --format='table(name,zone,status)'
   )
   ```

   On each running admission or edge node (for example `tr-fastpath-17` in
   `us-central1-a` and `tr-fastpath-18` in `us-central1-b`), run the check from
   "Taking a pinned release" step 3 (wrapped so a failure stops immediately
   without leaking `set -eu` into your shell):

   ```bash
   (
     set -eu
     cat /opt/fastpath/release
     pid="$(systemctl show fastpath -p MainPID --value)"
     case "$pid" in
       ''|[!123456789]*|*[!0123456789]*)
         echo "refusing: invalid fastpath MainPID: ${pid}" >&2
         exit 1
         ;;
     esac
     sudo sha256sum "/proc/${pid}/exe" /opt/fastpath/fastpath
   )
   ```

   `/opt/fastpath/release` must be at or past the writer commit, and the two
   `sha256sum` digests must match (remember a reset alone leaves the old binary
   running until `sudo systemctl restart fastpath` after marking leaving and
   draining). If any node had to be replaced or restarted off an older binary,
   record a new `STOPPED_AT` and repeat the aged wait above.

4. **Record `CHECKED_AT`.** Once the Cloud Run check and node binary check both
   pass, record `CHECKED_AT` as the verified window's `END` timestamp printed
   by step 2 (`CHECKED_AT=...`), not the current time. This is enough because
   the window proves no old writer ran from its start to its end, every old
   writer stopped before its start, and any row lacking `lease_id` committed
   after its end is reported late (the backfill treats commits at or after
   `CHECKED_AT` as late).

### 2. Running the final backfill on a node

`fastpathctl lease-id-backfill` walks every open reservation through
`tr_reservation_by_expiry` with `settled = false` in bounded pages (default 500
rows per page; no limit on the total). The page limit bounds only each Spanner
page read, not process memory: the run-wide identity and hold-tracking maps
grow with the number of open authorizations walked (about 330 MiB per million
on 64-bit Go for ordinary already-set rows, excluding transient allocations, GC
headroom, Spanner buffers, and review lists), so the page limit does not bound
them. The first page read fixes a Spanner read timestamp (`read_at`), and
every later page across both phases (`expires_at IS NULL`, then
`expires_at IS NOT NULL`) reads at that exact timestamp
(`spanner.ReadTimestamp`), so each open reservation at that snapshot is counted
once even if heartbeats move `expires_at` forward mid-walk. Rows inserted after
that snapshot timestamp are new writers' rows and carry `lease_id` by
construction once the old-writer wait passed. If `-checked-at` is later than
`read_at`, the command refuses (exit `2`) without writing anything.

For each walked open reservation, a NULL or empty `authorization_id` or an
`authorization_id` absent from `tr_gateway_authorization` fails closed into
`linkage_mismatch_ids` (listed by `reservation_id`), is never written, and
blocks a clean result. For each found authorization, it checks
`tr_gateway_authorization.reservation_id`, `tr_gateway_authorization.key_hash`,
`tr_reservation.workspace_id` (must equal
`tr_gateway_authorization.workspace_id`), `tr_reservation.key_hash` (must equal
`tr_gateway_authorization.key_hash`), and (for open authorizations)
`tr_reservation_by_authorization` at `read_at` to establish that the walked
reservation is that authorization's own reservation, shares its workspace and
key hash, and is the only reservation pointing at it before deduplicating,
judging lateness, or writing. For every open authorization it also decodes
`payload.id`, `payload.workspace_id`, `payload.key_hash`, and
`payload.credit_reservation_id` using exact-key, last-key-wins JSON object
decoding matching Python's `read_gateway_authorization` and requires them to
equal `authorization_id`, the typed `tr_gateway_authorization.workspace_id` and
`tr_reservation.workspace_id`, the typed `tr_gateway_authorization.key_hash`
and `tr_reservation.key_hash`, the typed
`tr_gateway_authorization.reservation_id`, and the walked `reservation_id`: all
four are required on a leased payload (carries a non-null `fastpath_envelope`,
rejecting missing, null, empty, or non-string values), while on an unleased
payload every present identity field must be a matching non-empty string
(rejecting explicit contradictions including null, empty, or non-string values,
while genuinely absent legacy fields remain compatible). For an open
authorization whose `lease_id` is already set and non-empty (with otherwise
valid linkage and payload binding), it also opens `payload.fastpath_envelope`
(checking the workspace and `store.LeaseOfAuthorization(env.Auth)`), requires
`lease_id` to equal the envelope's lease and any present
`payload.fastpath_end_of_life` to equal the envelope's signed `EndOfLife` at
microsecond precision (matching the writers' truncation of sub-microsecond
nanoseconds), and reads `tr_lease` by primary key (once per distinct
`(workspace_id, lease_id)` per page snapshot) to verify the lease exists with
`retire_at IS NULL`; if the payload is unreadable or the envelope does not open,
the row is listed in `unopenable_ids`, if the payload is unleased, the opened
lease differs from `lease_id`, or `fastpath_end_of_life` disagrees with the
signed instant, it is listed in `linkage_mismatch_ids`,
if the lease row is absent, it is listed in `missing_lease_ids`, and if
`retire_at` is set, it is listed in `retired_lease_ids` (never rewritten, and
the reported row's own action does not clear `retire_at`) rather than counted in
`already_set`. A payload carrying `fastpath_end_of_life` while
`fastpath_envelope` is missing or null is a contradiction neither production
writer produces; it is listed in `unopenable_ids` (early or late, in the
snapshot or candidate transaction) rather than counted as `unleased`, and is
excluded from `after_checked_at` only when `fastpath_envelope` is absent or
null at the snapshot (a late candidate that had a non-null `fastpath_envelope`
at the snapshot and loses it before its fresh candidate transaction appears in
both `after_checked_at_ids` and `unopenable_ids`). Every verified owner hold
identity (`env.Auth` from `payload.fastpath_envelope`) opened in any phase
(snapshot including already-set and otherwise ineligible or mismatched rows,
fresh candidate resolution, and replacement checks whether valid or rejected)
is tracked across all pages of one run with all claimants kept and never
overwritten or dropped (a valid replacement adds its own fresh observation
without erasing the snapshot claimant); if distinct open gateway authorizations
share one owner hold, every colliding gateway authorization id (never
`env.Auth`) is listed in `linkage_mismatch_ids` and blocks a clean result (also
removing an earlier row's `already_set` count or a prior replacement's
`changed_before_write` count), while distinct owner holds on one lease remain
legitimate. Rows whose linkage or
payload binding is missing or inconsistent are listed in `linkage_mismatch_ids`
and never written.

**Stated limit:** `tr_gateway_authorization` has no index that enumerates open
rows lacking `lease_id`, and a full table scan of `tr_gateway_authorization` is
not allowed on the serving instance. Because the walk starts from open rows of
`tr_reservation`, two states cannot be visited: (1) an open leased authorization
whose reservation is already `settled = true`, and (2) an open leased
authorization whose open reservation instead points to another authorization
that points back to that reservation (for example, an open unleased
authorization). From consistent rows, no production writer (including a crash
between the two commits of the two-commit fallback or the leased settle path)
can produce either state. Starting from a hand-made `payload_only`
inconsistency, the Python refund path can settle one authorization together with
another's reservation; that state is likewise outside the walk. Those states are
reachable only by a hand-made inconsistency, are not enumerable without a full
table scan, and are invisible to every existing reservation-driven reaper
(`reap_expired_reservations_result`) too.

For each open authorization with no `lease_id` at `read_at` whose payload holds
a non-null `fastpath_envelope`, if its own reservation committed at or after
`-checked-at` (`tr_reservation.created_at`, the Spanner commit timestamp), or
its `tr_reservation.created_at` is NULL or unreadable, its authorization id is
recorded in `after_checked_at_ids` directly from the snapshot regardless of
payload binding, workspace match, or opening the envelope (so a row can appear
in both `after_checked_at_ids` and `unopenable_ids`, or in both
`after_checked_at_ids` and `linkage_mismatch_ids`) and whatever the fresh
per-row transaction later finds (settled, given a `lease_id`, or gone), and it
is **left untouched** (neither `lease_id` written nor any `retire_at` update
caused by the late row itself; repairing an early authorization on the same
retired lease still clears that lease's `retire_at`) in dry run and apply alike,
so a rerun, a lost commit reply, or an SDK retry of the callback can never turn
it into `already_set`. It then opens `payload.fastpath_envelope` with the front
door's current and accepted keys and checks that the envelope's workspace
matches the row, its `Lease` matches `store.LeaseOfAuthorization(env.Auth)`,
and any present `payload.fastpath_end_of_life` matches the envelope's signed
`EndOfLife` at microsecond precision (truncating sub-microsecond nanoseconds).
Each candidate is re-read fresh in its own transaction bounded to 20 seconds
inside `-timeout`, at LOW Spanner priority (including commits). If the
authorization row disappeared, it reads the walked `tr_reservation` by primary
key and lists that `reservation_id` in `linkage_mismatch_ids` whenever it is
still open (whatever its `authorization_id` now says: NULL, empty, the vanished
id, or another id), unless that other id names an open authorization whose own
pairing verifies (points back to that reservation, unique in
`tr_reservation_by_authorization`, matching non-empty `workspace_id` and
`key_hash`, readable payload without a stray `fastpath_end_of_life`, and either
unleased or carrying a matching `lease_id` whose opened envelope verifies
against an existing `tr_lease` with `retire_at IS NULL` and does not collide
with another open authorization's owner hold), in which case it increments
`changed_before_write`. Otherwise it reads `tr_reservation` by primary key and
refuses the write as a linkage mismatch if `settled` (other than a normal
concurrent atomic settle of both the reservation and the authorization
together), `created_at`, `workspace_id`, `key_hash`, or `authorization_id`
differs from the snapshot, or if the reservation was deleted; it also
re-verifies `tr_reservation_by_authorization` uniqueness and payload binding
(`payload.id`, `payload.workspace_id`, `payload.key_hash`, and
`payload.credit_reservation_id`, all four required when leased and every
present field checked when unleased). A still-open candidate must retain its
snapshot-verified envelope identity: if its payload lost `fastpath_envelope`,
its present `fastpath_end_of_life` disagrees with the signed instant, or
its opened envelope now names a different lease, hold authorization, or
end-of-life, it is listed in `linkage_mismatch_ids` (or `unopenable_ids` when
`fastpath_end_of_life` remains without a non-null `fastpath_envelope`) and
never written (a normal concurrent settlement still counts as
`changed_before_write`). If `lease_id` was
filled concurrently on an open row with the matching lease, it reads `tr_lease`
by primary key: a missing lease is listed in `missing_lease_ids`, a lease with
`retire_at` set is listed in `retired_lease_ids` (without clearing `retire_at`
for that row), and only if the lease exists with `retire_at IS NULL` does it
increment `changed_before_write` (missing or retired concurrent fills do not
increment `changed_before_write`), while preserving the snapshot's late
evidence.
When `-yes` is set and the row is not late, one read-write transaction per row
writes `lease_id` (guarding `authorization_id`, `workspace_id`, `key_hash`, and
`reservation_id`) and clears `tr_lease.retire_at` if the lease was retired but
not yet deleted. Without `-yes`, it writes nothing and reports what it would
write. `-checked-at` must be a UTC RFC 3339 timestamp ending in uppercase `Z`,
and `-key` is for local development only (use `-key-secret` in production).

SSH into an admitting node and read the envelope key flag(s) the running node
uses (so you pass the exact same pinned versions, including any accepted
previous keys during a rotation; see `docs/runbooks/fastpath-key-rotation.md`):

```bash
(
  set -eu
  pid="$(systemctl show -p MainPID --value fastpath)"
  case "$pid" in
    ''|[!123456789]*|*[!0123456789]*)
      echo "refusing: invalid fastpath MainPID: ${pid}" >&2
      exit 1
      ;;
  esac
  tr '\0' ' ' < "/proc/${pid}/cmdline"
  echo
)
```

Make sure `GOOGLE_SDK_GO_LOGGING_LEVEL` and `GRPC_GO_LOG_*`
(`GRPC_GO_LOG_SEVERITY_LEVEL`, `GRPC_GO_LOG_VERBOSITY_LEVEL`,
`GRPC_GO_LOG_FORMATTER`) are unset and `GODEBUG` does not contain `http2debug=1`
or `http2debug=2`; both `lease-id-backfill` and `lease-census` refuse to run
(exit `2`) before loading keys or opening Spanner if any of those is set. Also
ensure `SPANNER_EMULATOR_HOST` is unset before collecting production evidence,
because `fastpathctl` honors it even when given the production database resource
name. Each command block below is self-contained and runs inside a subshell with
`set -eu` and an explicit `SPANNER_EMULATOR_HOST` refusal first, so pasting a
block with `SPANNER_EMULATOR_HOST` set exits non-zero without executing
`fastpathctl` (and without terminating your interactive shell or leaving
`set -eu` enabled). Substitute the placeholders (`CURRENT_VERSION` with a single
positive integer version number, never `latest`; `ACCEPT_KEY_SECRET_VERSIONS` in
the rotation blocks with the comma-separated full pinned secret version resource
names from the running node's `-accept-key-secrets` flag, where each entry has
the form `projects/quill-cloud-proxy/secrets/fastpath-envelope-key/versions/N`
with a positive integer `N` and never `latest` or a bare version number such as
`.../versions/11,10`; and `CHECKED_AT_RFC3339_UTC`, ending in uppercase `Z`,
from the verified window's `END` recorded in step 1).

Run a dry run first. Adjust `-timeout` if there are many open rows; `-timeout`
covers loading keys (each secret keeps its own 15-second deadline inside it) as
well as the Spanner walk. This database keeps versions for one day
(`scripts/deploy/infra.sh`, `docs/spanner-reliability.md`), not Spanner's
1-hour default, and `lease-id-backfill` and `lease-census` refuse `-timeout`
above 6 hours so the first page's fixed read timestamp stays readable (other
`fastpathctl` commands are uncapped):

```bash
(
  set -eu
  if [ -n "${SPANNER_EMULATOR_HOST:-}" ]; then
    echo "SPANNER_EMULATOR_HOST is set: refusing" >&2
    exit 1
  fi
  DB=projects/quill-cloud-proxy/instances/trusted-router-nam6/databases/trusted-router
  KEY_SECRET=projects/quill-cloud-proxy/secrets/fastpath-envelope-key/versions/CURRENT_VERSION
  CHECKED_AT=CHECKED_AT_RFC3339_UTC
  /opt/fastpath/fastpathctl -database "$DB" -timeout 30m lease-id-backfill \
    -checked-at "$CHECKED_AT" -key-secret "$KEY_SECRET"
)
```

If an envelope key rotation is in progress (or a prior key is still within its
55-hour acceptance window or has not yet passed a census), pass the pinned
prior version(s) with `-accept-key-secrets` as comma-separated full resource
names (for example
`projects/quill-cloud-proxy/secrets/fastpath-envelope-key/versions/11` for one
prior key, or
`projects/quill-cloud-proxy/secrets/fastpath-envelope-key/versions/11,projects/quill-cloud-proxy/secrets/fastpath-envelope-key/versions/10`
for two; never a bare version number after a comma):

```bash
(
  set -eu
  if [ -n "${SPANNER_EMULATOR_HOST:-}" ]; then
    echo "SPANNER_EMULATOR_HOST is set: refusing" >&2
    exit 1
  fi
  DB=projects/quill-cloud-proxy/instances/trusted-router-nam6/databases/trusted-router
  KEY_SECRET=projects/quill-cloud-proxy/secrets/fastpath-envelope-key/versions/CURRENT_VERSION
  ACCEPT_KEY_SECRETS=ACCEPT_KEY_SECRET_VERSIONS
  CHECKED_AT=CHECKED_AT_RFC3339_UTC
  /opt/fastpath/fastpathctl -database "$DB" -timeout 30m lease-id-backfill \
    -checked-at "$CHECKED_AT" -key-secret "$KEY_SECRET" \
    -accept-key-secrets "$ACCEPT_KEY_SECRETS"
)
```

Review the dry-run summary, then apply with `-yes`. Because each block runs in
its own subshell, variables such as `ACCEPT_KEY_SECRETS` do not carry from the
dry-run block into the apply block. When no prior key is accepted, run:

```bash
(
  set -eu
  if [ -n "${SPANNER_EMULATOR_HOST:-}" ]; then
    echo "SPANNER_EMULATOR_HOST is set: refusing" >&2
    exit 1
  fi
  DB=projects/quill-cloud-proxy/instances/trusted-router-nam6/databases/trusted-router
  KEY_SECRET=projects/quill-cloud-proxy/secrets/fastpath-envelope-key/versions/CURRENT_VERSION
  CHECKED_AT=CHECKED_AT_RFC3339_UTC
  /opt/fastpath/fastpathctl -database "$DB" -timeout 30m lease-id-backfill \
    -checked-at "$CHECKED_AT" -key-secret "$KEY_SECRET" -yes
)
```

Whenever a prior key is accepted (matching the rotation dry-run block above),
run this self-contained rotation apply block instead, with the exact same
`CURRENT_VERSION` and `ACCEPT_KEY_SECRET_VERSIONS` values (each comma-separated
entry a full `projects/.../secrets/.../versions/N` resource name):

```bash
(
  set -eu
  if [ -n "${SPANNER_EMULATOR_HOST:-}" ]; then
    echo "SPANNER_EMULATOR_HOST is set: refusing" >&2
    exit 1
  fi
  DB=projects/quill-cloud-proxy/instances/trusted-router-nam6/databases/trusted-router
  KEY_SECRET=projects/quill-cloud-proxy/secrets/fastpath-envelope-key/versions/CURRENT_VERSION
  ACCEPT_KEY_SECRETS=ACCEPT_KEY_SECRET_VERSIONS
  CHECKED_AT=CHECKED_AT_RFC3339_UTC
  /opt/fastpath/fastpathctl -database "$DB" -timeout 30m lease-id-backfill \
    -checked-at "$CHECKED_AT" -key-secret "$KEY_SECRET" \
    -accept-key-secrets "$ACCEPT_KEY_SECRETS" -yes
)
```

A single JSON object is written to stdout (authorization ids, or reservation
ids in `linkage_mismatch_ids` when no authorization row exists, never envelopes,
payloads, or workspace ids):

- `applied`: `false` for a dry run, `true` with `-yes`.
- `read_at`: the fixed Spanner read timestamp of the walk snapshot.
- `refused`, `reason`: set when `CHECKED_AT` is later than `read_at` (nothing
  was written).
- `pages`, `reservations_scanned`, `open_authorizations`: total pages and rows
  visited (each reservation at `read_at` counted once).
- `already_set`, `unleased`, `settled_or_missing`, `changed_before_write`: rows
  left untouched. `already_set` counts only open authorizations whose existing
  `lease_id` matches their opened envelope, whose linkage and payload binding
  (including `key_hash`) are valid, whose `tr_lease` row exists with
  `retire_at IS NULL`, and whose verified owner hold (`env.Auth`) does not
  collide with another distinct open gateway authorization in the run (if a
  later row collides, the earlier row's count is removed). `settled_or_missing` counts only settled authorizations
  whose `reservation_id`, `workspace_id`, and `key_hash` match the walked open
  reservation (open reservations with a NULL or empty `authorization_id` or an
  absent authorization go to `linkage_mismatch_ids` instead).
  `changed_before_write` counts candidates that atomically settled (both rows
  together), were deleted (authorization row gone without leaving the walked
  reservation open, or leaving it pointing to an open authorization whose own
  pairing and, when leased, `lease_id`, envelope, live-lease, and owner-hold
  checks verify), or received a matching `lease_id` whose
  `tr_lease` row exists with `retire_at IS NULL` between the page walk and the
  fresh transaction without breaking linkage, payload binding, or envelope
  identity.
- `written` / `would_write`: eligible rows whose reservation committed strictly
  before `CHECKED_AT` that were updated with `lease_id` (or would be updated in
  dry run). Late rows are not counted here because they are never written.
- `retirements_cleared` / `would_clear_retirements`: distinct retired leases
  whose `retire_at` was cleared in the same transaction (or would be cleared in
  dry run). A late authorization causes no retirement update itself; if an early
  authorization and a late authorization share the same retired lease, repairing
  the early authorization clears that lease's `retire_at` while the late
  authorization causes no retirement update itself and remains untouched. The
  auditor's retirement sweep will retire cleared leases again once their open
  rows settle and their packs are done.
- `after_checked_at`, `after_checked_at_ids`, `old_writer_alive`: open
  authorizations lacking `lease_id` at `read_at` whose payload holds a non-null
  `fastpath_envelope` and whose own reservation's `tr_reservation.created_at`
  (commit timestamp) is at or after `CHECKED_AT`, or is NULL or unreadable.
  Recorded directly from the snapshot regardless of payload binding, workspace
  match, or opening the envelope (so a row can appear in both
  `after_checked_at_ids` and `unopenable_ids`, or in both `after_checked_at_ids`
  and `linkage_mismatch_ids`, and even if the fresh per-row transaction later
  finds the row settled, given a `lease_id`, or gone), listed by authorization
  id only, and left untouched in dry run and apply alike.
- `missing_lease`, `missing_lease_ids`: open leased rows (including rows whose
  `lease_id` is already set or was filled concurrently and matches the
  envelope) whose lease row is already gone from `tr_lease`; nothing was
  written.
- `retired_lease`, `retired_lease_ids`: open authorizations whose `lease_id` is
  already set (or was filled concurrently) and matches their opened envelope,
  while the matching `tr_lease` row has `retire_at` set; nothing was written
  and the reported row's own action did not clear `retire_at` (unlike an early
  row lacking `lease_id`, whose lease's `retire_at` is cleared when `lease_id`
  is written; repairing an eligible early sibling on that same lease during the
  pass can still clear the lease's `retire_at`).
- `unopenable`, `unopenable_ids`: open rows (including rows whose `lease_id` is
  already set) whose `payload` was unreadable, whose `payload` carried
  `fastpath_end_of_life` while `fastpath_envelope` was missing or null (in the
  snapshot or candidate transaction, early or late; not counted as `unleased`,
  and excluded from `after_checked_at` only when `fastpath_envelope` was absent
  or null at the snapshot; a late candidate that lost its envelope between the
  snapshot and its fresh candidate transaction appears in both
  `after_checked_at_ids` and `unopenable_ids`),
  whose `fastpath_envelope` could not be opened by any supplied key, whose
  envelope workspace disagreed with the row's `workspace_id`, or whose envelope
  `Lease` disagreed with `store.LeaseOfAuthorization(env.Auth)`; nothing was
  written.
- `linkage_mismatch`, `linkage_mismatch_ids`: open reservations whose
  `authorization_id` is NULL or empty or absent from `tr_gateway_authorization`
  (including when a candidate authorization disappeared before its fresh read
  while the walked reservation remained open with `authorization_id` NULL,
  empty, still naming the vanished row, or naming another id whose own open
  pairing and lease/hold checks do not verify; listed by
  `reservation_id`), and authorizations whose
  `tr_gateway_authorization.reservation_id` is NULL or empty, names a different
  reservation than the one walked, disagrees with `tr_reservation.workspace_id`
  or `tr_reservation.key_hash`, has more than one reservation pointing at it in
  `tr_reservation_by_authorization` (including across phases or settled
  reservations), has a missing, null, empty, non-string, or mismatched
  `payload.id`, `payload.workspace_id`, `payload.key_hash`, or
  `payload.credit_reservation_id` on a leased payload (or a contradictory
  present, null, empty, or non-string identity field on an unleased payload),
  has a present `payload.fastpath_end_of_life` that disagrees with the
  envelope's signed `EndOfLife` at microsecond precision (or is null, empty,
  non-string, or unparseable), already carries a non-empty `lease_id` that
  differs from its opened envelope's lease (or carries a `lease_id` with no
  `fastpath_envelope`, never rewritten), or fails the fresh candidate
  transaction's linkage, payload-binding, envelope-identity (a still-open
  candidate that lost `fastpath_envelope`, whose present `fastpath_end_of_life`
  disagrees with the signed instant, or whose opened envelope now names another
  lease, hold authorization, or end-of-life), envelope-lease, or
  `tr_reservation` primary-key check (`settled` without a matching settled
  authorization, `created_at`, `workspace_id`, `key_hash`, `authorization_id`,
  or missing reservation row, checked before `changed_before_write`), or share
  a verified owner hold identity (`env.Auth`) with another distinct open gateway
  authorization across any page of the run (every colliding gateway
  authorization id is listed, never `env.Auth`); nothing was written for the
  mismatched row (if an owner hold collision is discovered on a later row during
  a single-pass `-yes` run, an earlier unwritten row visited before the
  collision may already have been written with its own envelope's lease, which
  is why dry run runs first; the later row is never written). If an open authorization's own reservation is also late with a
  non-null envelope and no `lease_id`, it is also listed in
  `after_checked_at_ids`.
- `needs_review`: `missing_lease + retired_lease + unopenable + linkage_mismatch`.
- `clean`: `true` when `refused` is `false`, `old_writer_alive` is `false`, and
  `needs_review` is `0`.

Exit codes and what each means:

- `0`: clean (`refused` is `false`, `old_writer_alive` is `false`, and
  `needs_review` is `0`). A second `-yes` run after a clean `-yes` run writes
  nothing (`written` is `0`). An applied (`-yes`) run exiting `0` satisfies the
  backfill gate and allows asking `lease-census` below. Do **not** proceed to
  the reaper change on this exit code alone: the reaper change requires both
  this applied backfill exit `0` and an applied `lease-census -yes` exit `0`
  (step 3 below).
- `4`: `old_writer_alive` is `true` (wins over `3` and `0`). At least one open
  row lacking `lease_id` at `read_at` carried a non-null `fastpath_envelope`
  and had its own reservation committed at or after `CHECKED_AT` (or NULL or
  unreadable `tr_reservation.created_at`); it was recorded from the snapshot
  before opening the envelope (even if the supplied keys could not open it, or
  if it subsequently settled, received a `lease_id`, or disappeared), left
  untouched, and caused no `retire_at` update itself (repairing an early
  authorization on the same retired lease still clears that lease's `retire_at`).
  Exit `4` means repeat the old-writer wait, then rerun: find and
  stop the old writer (check `tr_gateway_authorization` and `tr_reservation` by
  primary key at LOW priority if needed), verify no old writer serves, record a
  new `STOPPED_AT` (now) once the newly found old writer is stopped, repeat step
  1 so the Monitoring window starts at or after that `STOPPED_AT`, set
  `CHECKED_AT` to the new verified window's `END`, then rerun
  `lease-id-backfill`. A permanently `NULL` (or unreadable)
  `tr_reservation.created_at` needs investigation and reconciliation before the
  gate can pass; repeating the wait cannot clear it. (Also resolve any ids in
  `missing_lease_ids`, `retired_lease_ids`, `unopenable_ids`, and
  `linkage_mismatch_ids` if present.)
- `3`: `needs_review > 0` (and `old_writer_alive` is `false`). Inspect the list
  for a person (below); never guess a `lease_id`.
- `2`: invalid arguments, a timestamp not in UTC RFC 3339 ending in uppercase
  `Z`, unpinned secret version, key shorter than 32 bytes, `-timeout` above 6
  hours, a disallowed debug-logging environment variable
  (`GOOGLE_SDK_GO_LOGGING_LEVEL`, `GODEBUG=http2debug=1|2`, or `GRPC_GO_LOG_*`),
  or `-checked-at` later than the walk's Spanner read timestamp (`refused` is
  `true`, `read_at` printed). Nothing was written.
- `1`: operational error loading keys, opening/querying/writing Spanner, or
  writing stdout. Printed errors contain only a short code and, where
  applicable, an authorization id (never a workspace id, key, or raw row key).
  In particular, if a later page fails with `FailedPrecondition` (the fixed read
  timestamp is too old), the command exits `1` without printing a clean result;
  earlier committed repairs stay committed, and recovery follows the
  incomplete-pass procedure below.

#### Recovering after an incomplete pass

After any `lease-id-backfill` pass that was interrupted or killed, failed,
exited with anything other than `0` or `4` (including `1`, `2`, or `3`), or
whose output was lost, do **not** reuse the earlier `STOPPED_AT`. The Monitoring
script has no memory of an incomplete pass, and a late row seen or missed during
it may have settled away. Verify again that no old writer serves, record a
**new** `STOPPED_AT` (now), and run the full wait from it in this exact order:

1. Resolve the cause of the failure (for example, add an omitted pinned key to
   `-accept-key-secrets`, resolve `missing_lease_ids`, `retired_lease_ids`,
   `unopenable_ids`, or `linkage_mismatch_ids`, or raise `-timeout` up to `6h`).
2. Verify again that no old Cloud Run writer or old fast path node serves:

   ```bash
   WRITER_COMMIT=WRITER_COMMIT_SHA bash <<'EOF'
   set -euo pipefail
   : "${WRITER_COMMIT:?set WRITER_COMMIT}"
   log() { printf '%s\n' "$*" >&2; }
   if ! command -v timeout >/dev/null 2>&1; then
     log "refusing: timeout (GNU coreutils) is required to bound external calls"
     exit 1
   fi
   PROJECT_ID=quill-cloud-proxy
   SERVICE=trusted-router
   REGIONS=(us-central1 us-east4 europe-west4 southamerica-east1)
   source scripts/deploy/_active_revision.sh
   gc() { timeout -k 10 60 gcloud --project "$PROJECT_ID" "$@"; }
   git rev-parse --verify "${WRITER_COMMIT}^{commit}" >/dev/null
   for region in "${REGIONS[@]}"; do
     rev_json="$(active_revision_json "$region" false)"
     name="$(printf '%s\n' "$rev_json" | python3 -c 'import json, sys; print(json.load(sys.stdin)["metadata"]["name"])')"
     src="$(revision_env "$rev_json" TR_SOURCE_REVISION)"
     if ! git merge-base --is-ancestor "$WRITER_COMMIT" "$src"; then
       log "refusing: ${region} ${name} (${src}) is behind ${WRITER_COMMIT}"
       exit 1
     fi
     printf '%s %s %s\n' "$region" "$name" "$src"
   done
   EOF
   ```

   Then run step 1.3 (`timeout -k 10 60 gcloud compute instances list ...`, plus
   the guarded release and `sha256sum` block on every running admitting and edge
   node).
3. Record a **new** `STOPPED_AT` (now, UTC RFC 3339 ending in uppercase `Z`),
   stopping without printing or retaining a stale value if `date` fails or
   returns empty:

   ```bash
   unset STOPPED_AT && STOPPED_AT="$(date -u +%Y-%m-%dT%H:%M:%SZ)" && test -n "${STOPPED_AT}" && echo "STOPPED_AT=${STOPPED_AT}"
   ```

4. Wait until at least 1 hour and 5 minutes after that **new** `STOPPED_AT`,
   then run the full step 1.2 Monitoring verification block with
   `WRITER_COMMIT=WRITER_COMMIT_SHA STOPPED_AT="$STOPPED_AT"` (running early
   with the new `STOPPED_AT` is refused) and record the newly printed
   `CHECKED_AT`.
5. Re-run the step 2 guarded `lease-id-backfill` dry-run block, then the
   guarded `-yes` block, with that new `CHECKED_AT` (use the rotation dry-run
   and rotation `-yes` blocks whenever a prior key is accepted).

Handling the list for a person (`missing_lease_ids`, `retired_lease_ids`,
`unopenable_ids`, and `linkage_mismatch_ids`):

- For `unopenable_ids`, first verify you did not omit a pinned rotation key
  from `-accept-key-secrets`. If a key was omitted, follow "Recovering after an
  incomplete pass" above (recording a new `STOPPED_AT` and running the full wait
  to obtain a new `CHECKED_AT`) and re-run with it included
  (re-enabling a disabled version first if needed, as
  `docs/runbooks/fastpath-key-rotation.md` describes). Otherwise read the row
  by primary key (`authorization_id`) at LOW priority to inspect its state (for
  example a malformed payload, a `fastpath_end_of_life` marker without a non-null
  `fastpath_envelope`, or an envelope whose `Lease` disagrees with
  `store.LeaseOfAuthorization(env.Auth)`) and resolve or settle it before
  proceeding.
- For `missing_lease_ids`, the lease row was already deleted (at least seven
  days after `retire_at`), whether `lease_id` was missing, already set, or
  filled concurrently. Never invent or assign a different `lease_id`. Read
  each `authorization_id` by primary key at LOW priority, reconcile or settle
  the row manually, follow "Recovering after an incomplete pass" above, and
  re-run `lease-id-backfill -yes` until it exits `0` with `needs_review` equal
  to `0`.
- For `retired_lease_ids`, an open authorization whose `lease_id` was already
  set (or filled concurrently) matches its envelope, yet its `tr_lease` row has
  `retire_at` set (which normal `RetireLease` prevents while an open row names
  the lease). Read the `authorization_id` and its `tr_lease` row
  `(workspace_id, lease_id)` by primary key at LOW priority, investigate why
  the lease was retired with an open authorization, and reconcile or settle the
  row (or confirm it is safe before clearing `retire_at`) manually. Then follow
  "Recovering after an incomplete pass" above until the applied pass exits `0`
  with `needs_review` equal to `0`.
- For `linkage_mismatch_ids`, each entry is an `authorization_id` (or a
  `reservation_id` when an open reservation had a NULL or empty
  `authorization_id` or named an absent authorization, including when a
  candidate authorization disappeared before its fresh read while the
  reservation stayed open without a verified open replacement pairing). Read the row by primary
  key and inspect its `tr_reservation` rows via
  `tr_reservation_by_authorization` at LOW priority to see why `authorization_id`
  or `reservation_id` is missing or disagrees, whether `workspace_id`,
  `key_hash`, or a leased payload's `id` / `workspace_id` / `key_hash` /
  `credit_reservation_id` (or an unleased payload's present identity field)
  differs, whether `payload.fastpath_end_of_life` disagrees with the envelope's
  signed `EndOfLife`, whether an already-set `lease_id` disagrees with
  `fastpath_envelope` (or lacks one), whether a still-open candidate lost
  `fastpath_envelope` or changed its envelope's lease, hold authorization, or
  end-of-life between reads, whether multiple distinct open gateway authorizations share the
  same verified owner hold identity (`env.Auth`), or whether multiple
  reservations point at the authorization. Reconcile the row pair manually,
  follow "Recovering after an incomplete pass" above, and re-run
  `lease-id-backfill -yes` until it exits `0` with `needs_review` equal to `0`.

### 3. Running the lease census

`fastpathctl lease-census` answers whether any open leased authorization row
was admitted before `T` (checking `tr_gateway_authorization.created_at`, stored
in `tr_gateway_authorization_by_lease`). Run it only after the final
`fastpathctl lease-id-backfill -yes` above has exited `0`. Remember that the
reaper change requires **both** the applied backfill pass exiting `0` **and**
the applied census pass exiting `0` (for step 4's `T` below), never one or the
other.

The census has two askers (`docs/design/fast-admission-terminals.md` section
4.1):

1. **Envelope key rotation** (`docs/runbooks/fastpath-key-rotation.md`): before
   removing an accepted key and disabling its secret version, in addition to
   the 55-hour wait. `T` is when the last node sealing with that key stopped.
2. **Step 4's wait for older streams**: before enabling the reaper change. `T`
   is when every router revision sent the new heartbeat fields
   (`docs/design/fast-admission-terminals.md` section 4.1, "step 4's wait for
   older streams, whose T is when every router revision sent the new fields").
   The router sends them from the deploy of #3592
   (`TR_FASTPATH_HEARTBEAT_FIELDS=true`), so `T` is when the last revision
   without it stopped serving in the last region, read from the revisions that
   serve and not from when the deploy began; **the `lease_id` writers' rollout
   is not that `T`**. If the setting is turned off and on again, `T` is the
   second time, and an earlier census no longer counts.

The cutoff is `T` plus one minute (covering admitting-process clock error on
`tr_gateway_authorization.created_at`). The command refuses to run earlier than
one hour after `T` (checked against both the local clock and Spanner's read
timestamp of the listing transaction).

In one read-only transaction it lists every unretired lease
(`retire_at IS NULL`) through `tr_lease_by_retirement`, one state at a time
(`open`, `draining`, `closed`). Then for each listed lease, with `-yes`, one
read-write transaction (at LOW Spanner priority including commits, bounded to
20 seconds inside `-timeout`) reads the lease row, skips it if it retired or
was deleted since the listing, raises `admit_floor` to the cutoff without ever
lowering it, and reads the full key prefix `(lease_id, false)` of
`tr_gateway_authorization_by_lease` with no row limit (columns `created_at`,
stored in the index, and `authorization_id`), stopping early only at the first
row whose `created_at` is strictly before the cutoff.

Without `-yes`, it reads only, raises no `admit_floor`, and reports what it
would do. It needs no envelope key. Because `tr_gateway_authorization_by_lease`
stores only `created_at` (not `payload` or `workspace_id`) and `lease-census`
takes no envelope key, the census cannot inspect `fastpath_envelope` or verify
that `lease_id` matches the envelope itself and names an existing, unretired
lease; that check runs in `lease-id-backfill`, which must exit `0` with `-yes`
before running `lease-census`.

On a node (or any host with Spanner access), once at least one hour has passed
since `T`, ensure `GOOGLE_SDK_GO_LOGGING_LEVEL` and `GRPC_GO_LOG_*` are unset,
`GODEBUG` does not contain `http2debug=1` or `http2debug=2` (`lease-census`
refuses with exit `2` before opening Spanner otherwise, so SDK debug logging
cannot print workspace ids from DML parameters), and `SPANNER_EMULATOR_HOST` is
unset before collecting production evidence (`fastpathctl` honors it even with
the production database resource name). Substitute the operator-supplied UTC RFC
3339 timestamp `T` ending in uppercase `Z`. The block runs inside a subshell
with `set -eu` and the `SPANNER_EMULATOR_HOST` refusal first, checks the dry
run's exit code explicitly, and runs `-yes` only when the dry run exits `0`:

```bash
(
  set -eu
  if [ -n "${SPANNER_EMULATOR_HOST:-}" ]; then
    echo "SPANNER_EMULATOR_HOST is set: refusing" >&2
    exit 1
  fi
  DB=projects/quill-cloud-proxy/instances/trusted-router-nam6/databases/trusted-router
  T=MILESTONE_RFC3339_UTC
  dry_rc=0
  /opt/fastpath/fastpathctl -database "$DB" -timeout 30m lease-census -t "$T" || dry_rc=$?
  if [ "$dry_rc" -ne 0 ]; then
    echo "lease-census dry run exited ${dry_rc}: refusing to apply" >&2
    exit "$dry_rc"
  fi
  /opt/fastpath/fastpathctl -database "$DB" -timeout 30m lease-census -t "$T" -yes
)
```

Exit codes and what each means:

- `0`: passed (`passed` is `true`, `leases_found` is empty). No unretired lease
  listed by this pass has an open authorization row created before `T` plus one
  minute, and with `-yes` every unretired lease listed now has `admit_floor` at
  or above the cutoff (a lease granted after the listing transaction is not
  checked by this pass; the design covers post-list grants by actual admission
  time, and a later pass lists them). Only a `-yes` run that exits `0` enforces
  the floor against paused admissions. For the reaper change, you need both this
  applied pass exiting `0` (with `T` set to when every router revision sent the
  new heartbeat fields) and the applied `lease-id-backfill -yes` pass exiting
  `0`. For envelope key retirement, you need both the 55-hour wait and this
  applied pass exiting `0` (with `T` set to when the key last sealed).
- `3`: failed (`passed` is `false`). One or more leases still have at least one
  open row created before the cutoff; `leases_found` lists those leases by
  `lease_id` only. With `-yes`, the raised `admit_floor` values remain in place
  and only rise, so no paused admission older than the cutoff can land under
  those leases afterward. Wait for the open rows to finish (minutes for an
  ordinary hold, up to a hold's life of 2 hours 20 minutes plus grace; inspect
  any row that remains open longer: a marked one whose settle the auditor kept
  in `tr_lease_quarantine` can stay open until it is mended, as "Stopping,
  and going back" says in its step 2), then rerun the complete guarded
  `lease-census` block above with the same `T` (do not skip the dry run by
  running `-yes` alone) so the dry run is re-checked and any lease granted
  since the previous listing is also checked and floored.
- `2`: invalid arguments, `T` not in UTC RFC 3339 ending in uppercase `Z`,
  `-timeout` above 6 hours, a disallowed debug-logging
  environment variable (`GOOGLE_SDK_GO_LOGGING_LEVEL`,
  `GODEBUG=http2debug=1|2`, or `GRPC_GO_LOG_*`), or refused because it is
  earlier than one hour after `T` (`refused` is `true` with `earliest` printed).
  No floor was raised. Wait until at least `earliest` (or fix the flags or
  environment) and re-run.
- `1`: operational error opening, reading, or writing Spanner or writing
  stdout. Printed errors contain only a short code and, where applicable, a
  lease id (never a workspace id, key, or raw row key). Inspect stderr and
  re-run.

## One-node canary gate for auditor commit budgets

There is no staging Spanner for the fast path. Run this gate on whichever
production pin first introduces the auditor commit-budget, quarantine, and
per-minute summary release (either a standalone prerequisite pin or the first
full step-4 reader release), after:

- the separate `NotFound`-mapping fix prerequisite is already deployed and
  running on every serving node (that commit is the predecessor release; never
  pin below it or below the retirement guard release `6cca24c2e`),
- the complete atomic change is merged (never pin a partial split), published by
  `.github/workflows/fastpath-release.yml`, and its `fastpath` and `sha256sums`
  digests are verified ("Pinning a release"), and
- `infra/fastpath_alerts.tf` (including `commit_too_large`,
  `commit_mutation_underestimate`, `lease_quarantined`, and
  `commit_failures_repeated`) is applied first so all four policies exist before
  any node emits those labels.

Because `Store.Commit` sets the fixed transaction tag `fastpath-commit-v2`
(the predecessor keeps `fastpath-commit`; statement request tags remain
`fastpath-commit`), Spanner hashes `fprint` from `transaction_tag` and isolates
`$CANARY_NODE`'s commits in `SPANNER_SYS.TXN_STATS_TOP_10MINUTE`.

**Placeholders in this section.** Set `PROJECT`, `INSTANCE`, `DATABASE`,
`DB=projects/$PROJECT/instances/$INSTANCE/databases/$DATABASE`, `CANARY_NODE`
and `CANARY_ZONE` (first serving node to roll), `PEER_NODE` and `PEER_ZONE`
(second serving node, held on the predecessor release), `LOADGEN_NODE` (the
load-generator VM), and `ADDRESS` (the serving address of the node being rolled). Inside
single-quoted `gcloud logging read` filters below, substitute `PROJECT`,
`CANARY_NODE`, `CHUNK_START_UTC`, and `CHUNK_END_UTC` with their literal values.

**No per-node Terraform pin.** `infra/fastpath.tf` supplies one
`fastpath-release` pin to both nodes, and the startup script installs it on
boot. An unplanned reboot or restart of `$PEER_NODE` can take the new
release mid-window, so the gate records and rechecks `$PEER_NODE`'s running
executable digest and `boot_id` at both ends.

**Live forced-handoff coverage is not observed.** Because normal rollouts wait
for a retiring node to own zero open leases before reset ("For each node
replaced" and "Taking a pinned release"), a 100-open-hold forced handoff is
verified by the mandatory controlled integration fixture before merge rather
than by this live gate. Live forced-handoff coverage (and its server-reported
`CommitStats`) remains unobserved until an unplanned forced exit occurs in
production (monitored by `commit_mutation_underestimate`, `underestimates`, and
informational `shape_manifest_100`). **Never induce a production exit or bypass
draining to zero open leases for this gate.**

### 1. Roll `$CANARY_NODE` first

Leave `$PEER_NODE` (`$PEER_ZONE`) on the deployed `NotFound`-fix
predecessor release. Roll `$CANARY_NODE` (`$CANARY_ZONE`) using "Taking a
pinned release" and the edge balancer drain rule in "Turning the edge on":

1. Mark it leaving (`sudo systemctl kill -s USR1 fastpath`), wait for
   `fastpathctl -database $DB node ADDRESS` to exit 0 (zero open leases), and
   then wait for
   `gcloud compute backend-services get-health tr-fastpath-edge-backend --global --project=$PROJECT`
   to report the node `UNHEALTHY` followed by a further 24 seconds (the
   authorize route's timeout).
2. Stop it, and only then reset it ("Taking a pinned release", step 2, says
   why): `sudo systemctl stop fastpath`, then
   `gcloud compute instances reset $CANARY_NODE --zone=$CANARY_ZONE --project=$PROJECT`.
3. Wait for `systemctl show google-startup-scripts -p ActiveState` to be
   inactive and `/opt/fastpath/release` to match the pinned commit.
4. Compare
   `sudo sha256sum /proc/$(systemctl show fastpath -p MainPID --value)/exe /opt/fastpath/fastpath`
   and confirm the hash equals the pinned release's `fastpath` digest.
5. If they differ (systemd started the prior binary at boot), send `SIGUSR1`
   (`sudo systemctl kill -s USR1 fastpath`), wait for
   `fastpathctl -database $DB node ADDRESS` to exit 0, and wait for
   `gcloud compute backend-services get-health tr-fastpath-edge-backend --global --project=$PROJECT`
   to report the node `UNHEALTHY` followed by a further 24 seconds before
   running `sudo systemctl restart fastpath`, then compare again.
6. Verify from `$PEER_NODE` that `fastpathctl -database $DB node ADDRESS`
   reports `"State": "serving"` and `"Live": true` at a new epoch and
   `curl -sS -o /dev/null -w '%{http_code}\n' http://ADDRESS/owner/ping` returns
   `204`.
7. Verify `/opt/fastpath/loadgen` on `$CANARY_NODE` matches the pinned
   release's verified `SHA256SUMS` and confirm no older `loadgen` process is
   running on the node.

Record `PROC_START_UTC` (`fastpath.service`'s UTC `ExecMainStartTimestamp`
truncated down to the second) and `PROC_PID` (`MainPID`) on `$CANARY_NODE`.

### 2. Record `$PEER_NODE` identity at `START_UTC` and recheck before proceeding

On `$PEER_NODE`, run:

```bash
sudo sha256sum /proc/$(systemctl show fastpath -p MainPID --value)/exe && cat /proc/sys/kernel/random/boot_id
```

Confirm the start digest equals the deployed `NotFound`-fix predecessor's
`fastpath` digest (not the new pin). Recheck that both the digest and `boot_id`
still match the original start values at `COLLECT_UTC` **and again immediately
before stopping `$PEER_NODE`** (including after any window extension). If
either changed, or the start digest already matched the new pin, the
observation is **void**.

Also recheck that `$CANARY_NODE`'s `MainPID` and `ExecMainStartTimestamp`
still match `PROC_PID` and `PROC_START_UTC` at `COLLECT_UTC` and immediately
before proceeding.

### 3. Choose the aligned window and freeze timestamps

Compare aligned 10-minute UTC buckets only (do not decide on
`TXN_STATS_TOP_MINUTE`, or on a byte aggregate in place of a bucket's own
comparison). Let `truncate_to_minute(t)` truncate `t` down to its UTC
minute (`:00Z`), and `minuteEnd(t) = truncate_to_minute(t) + 1m`.

1. **`[START_UTC, END_UTC)`:** pick exact 10-minute UTC boundaries (`:00:00Z`,
   `:10:00Z`, `:20:00Z`, `:30:00Z`, `:40:00Z`, `:50:00Z`) with `START_UTC`
   strictly after `$CANARY_NODE` began serving (so the startup-partial minute
   ends at or before `START_UTC`) and `END_UTC - START_UTC = 10m * K`
   (`K >= 1`). Each bucket `B_j` (`j = 1..K`) has
   `bucket_end_j = START_UTC + 10m * j` and owns the exact 10 minute-summary
   `window_end` values `bucket_end_j - 9m .. bucket_end_j`.
2. **`CUTOFF_UTC`:** the `window_end` of the **first** summary line with
   `window_end >= END_UTC + 1m` and `in_flight == 0`. If `END_UTC + 1m` still
   reports `in_flight > 0`, wait for the first subsequent `in_flight == 0` line
   (or hold and investigate if stalled). Record `cutoff_emit_timestamp`, the
   log entry's `timestamp` when `CUTOFF_UTC` emitted.
3. **`FREEZE_UTC`:** once `CUTOFF_UTC` is observed, record the operator's UTC
   timestamp `FREEZE_UTC` (current UTC time at the moment of freezing) in the
   rollout log.
4. **`DECISION_UTC`:** freeze an exact 1-minute-aligned (`:00Z`) UTC boundary
   for the startup-to-decision stop checks satisfying:

   ```text
   DECISION_UTC >= max(CUTOFF_UTC + 1m, minuteEnd(cutoff_emit_timestamp), truncate_to_minute(FREEZE_UTC))
   ```

   Evaluate `truncate_to_minute(FREEZE_UTC)` against the **recorded**
   `FREEZE_UTC`, not collection-time `now`. When `CUTOFF_UTC == END_UTC + 1m`,
   this is at least `END_UTC + 2m`, so any failed or zero-timestamp malformed
   attempt finishing during `CUTOFF_UTC`'s emission grace is included in
   `CUTOFF_UTC + 1m`. When advancing after a positive-`in_flight` hold, also
   require `DECISION_UTC' >= prior_DECISION_UTC + 1m`.
5. **`COLLECT_UTC`:** wait until `COLLECT_UTC >= DECISION_UTC + 1m` (past
   `DECISION_UTC + 20 s` `auditorTallyGrace`, log ingestion delay, and
   `SPANNER_SYS` bucket lag; at least `END_UTC + 3m` when
   `CUTOFF_UTC == END_UTC + 1m` and `DECISION_UTC == CUTOFF_UTC + 1m`).
6. **`in_flight == 0` on `DECISION_UTC`:** require `in_flight == 0` on the
   `DECISION_UTC` summary line as well. If `DECISION_UTC` reports
   `in_flight > 0`, **hold**, record a new UTC freeze timestamp `FREEZE_UTC'`,
   choose a later exact 1-minute-aligned
   `DECISION_UTC' >= max(DECISION_UTC + 1m, truncate_to_minute(FREEZE_UTC'))`
   while retaining the existing `[START_UTC, END_UTC)` and `CUTOFF_UTC`, wait
   until `COLLECT_UTC' >= DECISION_UTC' + 1m`, and re-run the checks below (or
   investigate if stalled).

### 4. Query `SPANNER_SYS.TXN_STATS_TOP_10MINUTE`

Run in contiguous bounded chunks of at most 1 hour (at most 6 buckets per
chunk), setting `CHUNK_FIRST_10M_END = CHUNK_START + 10m` and
`CHUNK_END_PLUS_10M = CHUNK_END + 10m` (using `>=` and `<`, never `BETWEEN`),
at low priority with `--timeout=15s` and `--format=json` (preserving unrounded
`avg_bytes`; do not use `ROUND()`):

```bash
gcloud spanner databases execute-sql $DATABASE \
  --instance=$INSTANCE --project=$PROJECT \
  --priority=low --timeout=15s --format=json --sql="
SELECT interval_end, fprint, transaction_tag,
       attempt_count, commit_attempt_count, commit_abort_count,
       commit_retry_count, commit_failed_precondition_count,
       avg_bytes, avg_participants, avg_commit_latency_seconds
FROM SPANNER_SYS.TXN_STATS_TOP_10MINUTE
WHERE transaction_tag = 'fastpath-commit-v2'
  AND interval_end >= TIMESTAMP 'CHUNK_FIRST_10M_END'
  AND interval_end < TIMESTAMP 'CHUNK_END_PLUS_10M'
ORDER BY interval_end
LIMIT 50"
```

Assert every chunk returns strictly fewer than 50 rows (else **hold**). Report
raw `commit_abort_count`, `commit_retry_count`, and
`commit_failed_precondition_count` alongside each bucket (`commit_abort_count`
includes transactions aborted before `Commit`, which add to `attempt_count` and
not to `commit_attempt_count`; `TXN_STATS_TOP_10MINUTE` has no mutation-count
column and is top-N selective).

### 5. Query `$CANARY_NODE` logs from `PROC_START_UTC` to `COLLECT_UTC`

Run all three queries in contiguous non-overlapping bounded chunks of at most 1
hour (`--limit=200` each), and assert **strictly fewer than 200 entries** per
query (else **hold**). Plain stderr lines live in `jsonPayload.MESSAGE` and are
not sampled by `infra/logging_sampling.tf`.

```bash
# (a) Minute summary lines (startup-partial, quiet, measured, and trailing lines
# through DECISION_UTC; read to COLLECT_UTC so the window_end=DECISION_UTC line
# emitted after the 20 s grace plus ingestion delay is included; match by parsed window_end=)
gcloud logging read \
  'logName="projects/PROJECT/logs/fastpath_journal" AND labels."unit"="fastpath.service" AND labels."compute.googleapis.com/resource_name"="CANARY_NODE" AND jsonPayload.MESSAGE:"fastpath auditor: window_end=" AND timestamp>="CHUNK_START_UTC" AND timestamp<"CHUNK_END_UTC"' \
  --project=$PROJECT --limit=200 --format='table(insertId,timestamp,jsonPayload.MESSAGE)'

# (b) Structured alerts from PROC_START_UTC to COLLECT_UTC
gcloud logging read \
  'logName="projects/PROJECT/logs/fastpath_journal" AND labels."unit"="fastpath.service" AND labels."compute.googleapis.com/resource_name"="CANARY_NODE" AND labels.fastpath_alert:* AND timestamp>="CHUNK_START_UTC" AND timestamp<"CHUNK_END_UTC"' \
  --project=$PROJECT --limit=200 --format='table(timestamp,labels.fastpath_alert,jsonPayload.subject,jsonPayload.message)'

# (c) Diagnostic slow-round, commit-failure, and watchdog lines from PROC_START_UTC to COLLECT_UTC
gcloud logging read \
  'logName="projects/PROJECT/logs/fastpath_journal" AND labels."unit"="fastpath.service" AND labels."compute.googleapis.com/resource_name"="CANARY_NODE" AND (jsonPayload.MESSAGE:"auditor: a round of commits took " OR jsonPayload.MESSAGE:"auditor: spanner commit failed:" OR jsonPayload.MESSAGE:"has been under way " OR jsonPayload.MESSAGE:"service: the process had not stopped") AND timestamp>="CHUNK_START_UTC" AND timestamp<"CHUNK_END_UTC"' \
  --project=$PROJECT --limit=200 --format='table(timestamp,jsonPayload.MESSAGE)'
```

Also run query (b) without
`AND labels."compute.googleapis.com/resource_name"="CANARY_NODE"` in 1-hour
chunks (strictly fewer than 200 entries each) so alerts on `$PEER_NODE` are
visible. Query (c)'s failure and slow-round lines are rate-limited to 1 per
30 s per key; query (a)'s exact integer counters and query (b)'s alerts are
authoritative. Because query (a) filters by log-entry `timestamp`, deduplicate
strictly by `insertId` only if a manual retry overlaps chunk edges, then match
lines by their parsed `window_end=` through `DECISION_UTC`; two distinct
`insertId` entries sharing any `window_end` fail the completeness check, and if any later summary line returned before `COLLECT_UTC`
shows a stop condition, hold as well. See `fastpath-alerts.md` ("The auditor's
minute summary line") for every field's definition.

Also check the auditor subscription's `oldest_unacked_message_age` (against
`fastpath_auditor_lag` at 120 s / 60 s), redelivery counts, Spanner
high-priority CPU against the 45% alarm
(`scripts/deploy/spanner-alerts/high-priority-cpu.yaml`), and
`fastpath-read-drain-since` latency via `SPANNER_SYS.QUERY_STATS_TOP_*` on
multi-pack leases (against `DrainOverdue = 10 m`).

### 6. Reconcile each 10-minute bucket (`B_1..B_K`)

For each bucket `B_j`, sum its 10 `period_s=60` lines (`bucket_end_j - 9m ..
bucket_end_j`) for `node_attempts`, `node_skipped`, `node_successes`, and
`node_est_bytes_sum`, and write
`node_invocations = node_attempts - node_skipped` (actual `Store.Commit`
invocations). A bucket `B_j` is **reconciled** iff:

1. The complete startup-to-decision sequence check (including `CUTOFF_UTC`)
   passes (step 7, stop condition (c)), so `B_j` has exactly 10 complete,
   parseable `period_s=60` lines with no missing, partial, or duplicate lines.
2. Every line passes all accounting identities and zero-error/zero-late checks
   (step 7, stop conditions (a) through (c)).
3. `TXN_STATS_TOP_10MINUTE` has **exactly 1** row with
   `interval_end == bucket_end_j` and
   `transaction_tag == 'fastpath-commit-v2'`, or none if
   `node_invocations == 0`, with all selected columns non-null and every
   measurement finite and not negative.
4. Aborts and retries balance within the bucket:
   `commit_retry_count < attempt_count` (or both `0`),
   `commit_abort_count == commit_retry_count`, and
   `attempt_count - commit_retry_count <= commit_attempt_count <= attempt_count`.
5. `transactions == node_invocations`, where
   `transactions = attempt_count - commit_retry_count` (both `0` without a
   row). The Spanner client retries an aborted attempt inside the node's one
   invocation, and Spanner counts each attempt; without the retries its count
   is of the transactions the node asked for.
6. `avg_bytes * attempt_count <= node_est_bytes_sum`, and, for
   `node_successes > 0`, `avg_bytes * node_successes <= node_est_bytes_sum`
   (unrounded; empirical corroboration of the byte-estimation model, not proof
   of a per-transaction maximum).

**A commit under way at an edge.** The node counts a commit by its commit
timestamp and Spanner when it completes, so one commit can be missing from its
own bucket and extra in the next. Two neighbouring buckets `B_j` and `B_j+1`
that meet items 1 to 4 but not 5 are reconciled together iff
`transactions - node_invocations` is `-1` in `B_j` and `+1` in `B_j+1`, and the
node's `bucket_end_j` line has `successes > 0`, with `node_invocations > 0` in
`B_j+1` too. Each still meets item 6 alone.
With `written = avg_bytes * attempt_count`, the commit that left `B_j` must also
fit, whichever it was and whatever it wrote:

- `written_j <= node_est_bytes_sum_j - est_bytes_max` of the `bucket_end_j`
  line: what stayed fits without the largest estimate it can have lost.
- `written_j + written_j+1 <= node_est_bytes_sum_j`: the bytes of the commit are
  in `B_j+1`, so the two hold all that `B_j`'s own commits wrote.

Every other difference holds: one in the other direction, one that the next
bucket does not cancel, a larger one, and one at `START_UTC` or `END_UTC`. These
are totals, so they cannot prove that the missing commit and the extra one are
the same, or that the aborts and retries of item 4 are.

**Retries.** `commit_retry_count` must be at most 5% of `transactions` in each
bucket, or 3 if that is more, and at most 2% over the window. Healthy auditors
stayed under 3% in any bucket and under 0.5% in any hour of four days (measured
2026-12-16). More means that the commits contend or that Spanner is in trouble,
and the release may be the cause.

### 7. Decision rule

Roll `$PEER_NODE` only when **Clear** holds. On active failures or quota
rejections, roll `$CANARY_NODE` back to the `NotFound`-fix predecessor via
pin revert (below).

- **Void:** `$PEER_NODE`'s executable digest or `boot_id` changed between
  the original `START_UTC` and the recheck at `COLLECT_UTC` or immediately
  before stopping `$PEER_NODE`, or its start digest already matched the
  new pin.
- **Stop (hold on `$CANARY_NODE`):**
  - *(a) Mutation underestimate:* on any summary line from `L_0` through
    `DECISION_UTC` (inclusive, including the startup-partial minute, or any
    later line returned before `COLLECT_UTC`), `underestimates > 0`, or any
    `commit_mutation_underestimate` alert.
  - *(b) Disqualifying failures, malformed results, cancellations, restarts, or
    alerts (integrity-alert hold):* across `L_0..DECISION_UTC` (including
    startup-partial, trailing-to-`CUTOFF_UTC`, and
    `CUTOFF_UTC + 1m .. DECISION_UTC` lines, plus any later line returned before
    `COLLECT_UTC`) and alerts from `PROC_START_UTC` through `COLLECT_UTC`:
    `$CANARY_NODE`'s `MainPID` or `ExecMainStartTimestamp` changed;
    `failures > 0`, `malformed > 0`, `skipped > 0`; any `lease_quarantined`
    alert (including `code=pack_cell_limit`), any `commit_failures_repeated`
    alert, any unexplained `commit_too_large` alert, any unexplained
    `refusals > 0` (recognized conditional refusals; the evaluator holds on
    every one, and its reason `conditional refusal` alone may be passed with
    the explanation in the rollout log); or **any unresolved
    `audit_fault`, `fault_usage`, `gap`, or other existing auditor integrity
    alert** (`unreadable_record`, `unappliable_record`, `record_of_no_lease`,
    `record_of_other_region`, `unreadable_pending_work`, `fleet_audit_fault`, or
    `other`, including alerts in the unfiltered cross-node query (b)). A successful commit can pass
    `acceptCommitResults` and supply valid `CommitStats` while publishing
    `AuditFault` or `Faults`, and `stopAtGap` can raise `gap` after a
    dirty-prefix commit succeeds, without incrementing `failures`, `malformed`,
    `underestimates`, or `refusals`. Follow the incident procedures in
    `fastpath-alerts.md` (`fastpathctl -database $DB status WORKSPACE` and
    `fastpathctl -database $DB audit WORKSPACE`, turning off the
    affected workspace where required); **write down in the rollout log any
    determination that a historical or unrelated alert does not implicate the
    candidate before proceeding.**
  - *(c) Truncated, missing, late, null, or irreconcilable evidence:* any SQL
    query returns 50 rows or any logging query returns 200 entries; any summary
    line in `L_0..DECISION_UTC` (or returned before `COLLECT_UTC`) fails to
    parse or violates `attempts == successes + failures + skipped`,
    `sum(failure_classes) == failures`, `stats_callbacks == successes`,
    `stats_missing_callbacks == 0`, `stats_nil == 0`,
    `accepted_entries == committed_leases + refusals + malformed`,
    `est_bytes_max <= est_bytes_sum <= attempts * est_bytes_max`,
    `late_attempts >= 0`, `in_flight >= 0`, or cumulative `late_total`
    monotonicity (`L_0.late_total == L_0.late_attempts`,
    `L_k.late_total == L_{k-1}.late_total + L_k.late_attempts`, or more across
    a line missing after `DECISION_UTC`); no `CUTOFF_UTC`
    line (first line with `window_end >= END_UTC + 1m` and `in_flight == 0`) is
    present (keep waiting, or hold and investigate if stalled); `FREEZE_UTC` is
    not recorded, or `DECISION_UTC` is not on an exact 1-minute UTC boundary
    `>= max(CUTOFF_UTC + 1m, minuteEnd(cutoff_emit_timestamp), truncate_to_minute(FREEZE_UTC))`
    (evaluated against the recorded `FREEZE_UTC`, not collection-time `now`, and
    `>= prior_DECISION_UTC + 1m` when advancing), or query (a) ran before
    `COLLECT_UTC >= DECISION_UTC + 1m`; after deduplicating by `insertId` and
    sorting by `window_end`, the earliest line `L_0` does not have `period_s` in
    `0..59` and `minuteEnd(PROC_START_UTC) <= L_0.window_end <= START_UTC`; any
    1-minute step from `L_0.window_end` through `DECISION_UTC` (inclusive) is
    missing; any minute appears with two distinct `insertId` entries; any line after
    `L_0` through `DECISION_UTC` has `period_s != 60`; `late_total > 0` on
    `CUTOFF_UTC` or `DECISION_UTC`; `in_flight > 0` on `DECISION_UTC`
    (intermediate lines need only `in_flight >= 0`; hold, record a new
    `FREEZE_UTC'`, choose a later aligned `DECISION_UTC'` retaining
    `[START_UTC, END_UTC)` and `CUTOFF_UTC`, wait until
    `COLLECT_UTC' >= DECISION_UTC' + 1m`, and re-check `L_0..DECISION_UTC'`,
    alerts/diagnostics through `COLLECT_UTC'`, and process identities); zero
    active reconciled buckets (`sum(node_successes) == 0` across `B_1..B_K`); or
    any bucket is not reconciled by step 6, alone or with one neighbour; or
    retries exceed step 6's limit in a bucket or over the window.
  - *(d) Per-bucket byte-model discrepancy:* step 6's item 6 fails in any
    bucket.
  - *(e) Liveness, watchdog, or CPU regression:* from `PROC_START_UTC` through
    `COLLECT_UTC` (covering `L_0..DECISION_UTC`), any watchdog termination
    (`has been under way `, `ErrCommitStalled`, or
    `service: the process had not stopped`), monotonically growing
    `pending_count`, `pending_bytes`, or `oldest_delivery_age_ms` (or
    `fastpath_auditor_lag`) (never falling across the observation and rising
    in at least three minute-to-minute steps; one or two late upticks are
    work in flight), or Spanner high-priority CPU approaching or
    breaching the 45% alarm
    (`scripts/deploy/spanner-alerts/high-priority-cpu.yaml`).
- **Count mismatch or retries:** if the only reason to hold is that the last bucket, which
  has a row, differs by `-1` with `successes > 0` on its last line, a commit may
  have been under way at `END_UTC`: extend `END_UTC` one bucket, past the cap
  below if need be, and evaluate again.
  Otherwise hold and find the transaction that one side cannot account for.
  `SPANNER_SYS.TXN_STATS_TOP_MINUTE` has the same columns by the minute for 6
  hours. For retries, find what aborted the commits: lock contention
  (`SPANNER_SYS.LOCK_STATS_TOP_10MINUTE`), a schema change, high CPU or a network
  fault. Neither is waived, and `START_UTC` never moves past a bucket that
  failed. If the investigation clears the release, record it in the rollout
  log, repeat step 1 on `$CANARY_NODE`, and observe from its new
  `PROC_START_UTC`.
- **Extend and 60-minute quiet-window cap (do not roll `$PEER_NODE` yet):**
  no void or stop condition fired (so `sum(node_successes) >= 1`), but summing
  **only inside reconciled buckets `B_1..B_K`** of the current window yields `0`
  for either `shape_charged_accounting` (transaction with at least one accepted
  lease having at least one winner with `Charge > 0`) or `shape_return_heavy`
  (transaction with at least 5 executed positive return operations that actually
  released money in the winning transaction callback, counted once per operation
  even across multiple donors, summed across accepted leases).
  `shape_manifest_100` is informational only and does not gate rollout. Extend
  `END_UTC` in aligned 10-minute UTC increments, keeping additional SQL and log
  queries in bounded 1-hour chunks (strictly fewer than 50 rows / 200 entries),
  waiting for the new `CUTOFF_UTC`, recording a new `FREEZE_UTC` and freezing a
  new aligned `DECISION_UTC`, waiting until `COLLECT_UTC >= DECISION_UTC + 1m`,
  and re-checking `L_0..DECISION_UTC` continuity, `in_flight == 0` on
  `DECISION_UTC` (advancing if positive while keeping the extended window and
  its `CUTOFF_UTC`), alerts/failures (including integrity alerts), and process
  identities, until both shapes are `>= 1` or the current aligned window reaches
  **60 minutes** (`K = 6` aligned 10-minute buckets). If after 60 minutes either
  shape is still `0` with no void or stop condition (and
  `sum(node_successes) >= 1`), record `"not observed"` for the missing shape(s)
  along with `START_UTC`, `END_UTC`, `CUTOFF_UTC`, `FREEZE_UTC`, `DECISION_UTC`,
  and reconciled bucket counts in the rollout log, and proceed. Also record live
  forced-handoff coverage (`shape_manifest_100`) as `"not observed"` unless an
  unplanned forced handoff organically reported `>= 1` inside reconciled
  buckets. **Never** induce a production exit for the gate, and **never** waive
  `sum(node_successes) == 0`.
- **Clear:** only when no void or stop condition holds, the extend rule is
  satisfied, and both nodes' process identities (step 2) pass an immediate
  pre-rollout recheck, roll `$PEER_NODE` (`$PEER_ZONE`) using every sub-step of
  step 1. Before repeating step 1's commands for the peer, apply these role
  substitutions: replace `$CANARY_NODE` with `$PEER_NODE`, `$CANARY_ZONE` with
  `$PEER_ZONE`, `ADDRESS` with `$PEER_NODE`'s serving address, and run sub-step
  6's verification from `$CANARY_NODE` instead of `$PEER_NODE` (the canary-only
  `PROC_START_UTC` and `PROC_PID` capture after step 1 is not needed). Wait,
  before both the stop and reset (`sudo systemctl stop fastpath`, then
  `gcloud compute instances reset $PEER_NODE --zone=$PEER_ZONE --project=$PROJECT`)
  and any second restart, for `fastpathctl -database $DB node ADDRESS` to exit 0
  and for
  `gcloud compute backend-services get-health tr-fastpath-edge-backend --global --project=$PROJECT`
  to report `UNHEALTHY` followed by a further 24 seconds. Then update
  `$LOADGEN_NODE`.

### 8. Update `$LOADGEN_NODE` and rollback note

`$LOADGEN_NODE` runs no `fastpath` systemd unit and joins no membership:
do not run `systemctl show fastpath -p MainPID`, `SIGUSR1`, or
`fastpathctl -database $DB node` on it. Because `ignore_changes = [metadata_startup_script]`
means it may hold an older startup script that skips digest verification,
checking `/opt/fastpath/release` alone is not enough. While it is off, the
steps below wait until it is next started (`fastpath-p1.md`, "Before a run"):

1. Inspect and quiesce running jobs (`pgrep -af 'loadgen|fastpathwatch'`).
2. Update the installation after applying the pin (reset the VM, replace via
   `terraform apply -replace` if its startup script predates verification, or
   run `sudo google_metadata_script_runner startup` once quiesced).
3. Download and verify the pinned release's `SHA256SUMS` against
   `fastpath-release-sums-sha256`, verify `sha256sum /opt/fastpath/loadgen`
   matches its `SHA256SUMS` line, and verify `/opt/fastpath/release` matches the
   pin.
4. Confirm no older `loadgen` process remains active (and any later `loadgen`
   process's `/proc/<pid>/exe` matches `/opt/fastpath/loadgen`).

To roll back a standalone prerequisite pin before later step-4 releases run,
open a pin PR setting `local.fastpath_release` back to the deployed
`NotFound`-fix predecessor release (never below `6cca24c2e` or the `NotFound`
fix; keep the predecessor entry in `local.fastpath_release_digests`), apply
Terraform, and roll each serving node on the new pin one at a time using step 1
(substituting that node's name for `$CANARY_NODE`, its zone for `$CANARY_ZONE`,
its serving address for `ADDRESS`, and the other serving node as the sub-step 6
verifier, and waiting for `fastpathctl -database $DB node ADDRESS` exit 0 plus
edge backend `UNHEALTHY` and a further 24 seconds before each stop and reset,
the stop first, and any second restart) plus `$LOADGEN_NODE`.
Multi-pack `tr_lease_winners` rows remain readable by the predecessor release.
Keep the four new alert policies in `infra/fastpath_alerts.tf` until the source
change is reverted (they are inert when unemitted).
