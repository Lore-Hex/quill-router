# The fast path when a region is lost

Status: us-central1's nodes serve, and us-east4 is on trial (section 9, step 8): it has
two nodes, which no customer's request reaches. Its settle log and archives are in
`infra/fastpath_second_region.tf`. Section 9 lists the steps.

This builds on section 4 of
[`fast-admission-and-batched-settlement.md`](fast-admission-and-batched-settlement.md)
("the design" below), "When an owner's region is lost" among it, and on
[`fast-admission-terminals.md`](fast-admission-terminals.md): decision 10, one
billing region per customer, and section 4.2, what a marked row's settle needs.

## 1. The decision

1. **First, Python alone carries new requests without us-central1.** It runs in
   four regions already. A few routes, a worker and some tools still end in
   us-central1, and section 3 frees them. Today's load needs no more.
2. **Then a second cell of nodes in us-east4**, for the load that Python could
   not carry. A cell is everything of the fast path in one region: nodes,
   settle log, records, archives, auditors. The two share the database.
3. **One cell takes the new requests at a time.** The load balancer prefers
   us-central1 and goes to us-east4 when us-central1 has no healthy node.

Part one (sections 3 and 4) is specified here. Part two (section 5) is the
shape, and the list of what each of its changes must meet. Each of those is
reviewed as code of its own.

**No change to Spanner:** no table, no column, no node.

### Why cells, and not one fleet over two regions

The first version of this note gave each workspace a home in one of two
regions of one fleet. Its review found fourteen ways to go wrong, most of them
from nodes of two regions working on the same things: a log read by the other
region's auditor, a cut link that has each side revoke the other's healthy
leases, one node's setting that decides for both. With cells, the code that
picks owners and peers is the code that runs today, and sees its own nodes
alone.

What it costs: the second cell is idle on most days. Section 6 has it work
every minute all the same, and carry everything on planned days.

## 2. What holds already

- **Leases do not rest on who owns a workspace** (the design, 4.3). Two owners
  hold two leases, and neither can spend the other's. So a workspace may have
  leases in both cells while the traffic moves.
- **A grant counts every lease of the workspace**, wherever it is, in one
  transaction (`store.Grant`), by the design's definition of exposure. The
  tier's allowance bounds that. It does not bound what was spent and booked
  already, and an overrun that the auditor has not booked is not in it yet.
- **A terminal names its lease and its owner.** A front door that cannot reach
  the owner writes the terminal to the drain log, which is a Spanner table.
- **A lease has a region**, and only that region's ticker publishes its ticks.

## 3. Part one: new requests without us-central1

When the nodes are gone, a gateway's first attempt fails: at once when the
balancer has taken them out, and in the first seconds of an outage perhaps only
when the attempt's own time is up. Its retries go to `/v1` and the same path,
which never leads to the nodes. The rest needs these:

| What | Today | What it gets |
|---|---|---|
| Retried authorizes, and all of the control plane | one backend with Python's four regions. The balancer picks the nearest, and nothing tells it that a region answers with errors. So the gateways next to us-central1 would go on asking it | below |
| Retried settles, every refund, and the heartbeats that `fastpath_edge_heartbeat_weight` does not send to the nodes, retried ones among them | one backend with us-central1's Python alone | below |
| The settle outbox | a worker, and a scheduled drain behind it, both in us-central1. Without them two things wait: an intent in the outbox that its own request did not finish, and the reservation of a request whose gateway died. Neither is lost by waiting, but what they have not booked or given back stays reserved | one command in the runbook below, which starts the same schedule in us-east4 every minute, against the router there. Nothing stands by for it on a normal day: a second worker would be on all year, and a paused schedule would keep an old token after the next rotation. An intent of a leased request is not given up because the fast path has not decided it, however long an outage lasts: such a try does not count towards the eight, unless the intent has no creation time. What else counted before still does |
| The deploy watchdog | cannot tell what a backend of two regions served, and drops what it cannot match with Terraform | nothing for now: it watches deploys, and none runs while the runbook is in use |
| Terraform | its state is in us-central1 | the way back in an outage is a `gcloud` command in a runbook, not an apply |

**The two backends of Python.** A serverless backend has no health check. The
one of the terminals stays with us-central1 on a normal day: settles that
us-east4 took were measured to be several times slower, and from Europe most
failed. So there are two steps.

1. **By hand, now:** one runbook, `docs/runbooks/region-out.md`. It says how to
   tell that it is time, and has the commands that take us-central1 out of the
   backend with four regions, that give the terminals' backend us-east4's Python
   in place of us-central1's, that start the schedule, and that put each back. A
   deploy puts a missing region into the first backend again, and an apply undoes
   the second, so the runbook stops both workflows first. Each part is tried for
   an hour on a quiet day. For the terminals' backend the trial reads the times
   of the requests that this backend served, not of all settles.
2. **By itself, later:** the balancer's outlier detection, which leaves a
   region that answers with errors. `gateway-billing-edge.md` has what is known
   of it, and it was never measured here. The backend with four regions gets it
   first, after a drill on a backend of its own. In the terminals' backend
   us-east4 would then take its own gateways' share every day, so that waits
   until the nodes answer settles and heartbeats, and this backend carries
   retries and refunds.

### What part one does not save

- **The requests that were open on a lease.** A marked row's settle is decided
  by its lease, and Python can only ask a front door. With none left it keeps
  nothing. The gateway parks its copy in its bucket and sends it again every
  minute or two, with no limit of age (`fast-admission-terminals.md`, 4.2). So
  when the region is back, the copy and the auditor's reap race: the request is
  charged in full, or at its last heartbeat, or not at all. The design names
  this loss (4.8). It is what was open at one moment, and nothing after. The
  second cell's front doors take most of it: they write such a settle to the
  drain log.
- **The money that the lost leases hold.** It stays reserved until the region's
  log is read again. An owner asks for about a minute of a workspace's spending
  at a time, ten dollars at most in one lease. It is released or charged when
  the region is back. A customer that this leaves too little is refused as
  today when leases hold the balance.
- **What is not the fast path's.** The key that opens customers' own provider
  keys is in us-central1, and so is the image registry. The trial of step 1
  shows only what it exercises, so this list is not proven complete.

## 4. A lease that is too old to judge

This is a fault of today's design, with one region too. A settle that the log
acknowledged is gone after 31 days unread. The ticks after it are not: one of
them can set the lease's end below the lost settle, and what follows then reaps
the hold at an earlier heartbeat, or releases it. Nothing shows a gap. The
design leaves it to an operator to notice, and a machine that starts by itself
does not wait for one.

**So a lease that has no end stored yet and was granted 25 days ago or more, by
Spanner's clock, is stopped as one with a missing record is.** The store refuses
the ordinary commit, and the auditor stores a gap at the number after the last
one applied, pages, and only then lets go of the lease's deliveries. All else
exists: the auditors of every release that runs leave a lease with a gap alone,
whatever tick comes. So no end is set on it, and without an end no auditor reaps
or closes anything of it. It keeps no slot that another lease needs. Up to day
31 a refill can take it, and brings the lost settle back.

**`Renew` refuses such a lease too**, in its own transaction. An owner decides
only while its lease stands. One that was cut off, and is back after weeks,
would otherwise renew it, and decide open holds without the settle that was
lost.

A lease whose end is stored goes on as today, whatever its age. Every record of
its owner up to that end was applied when the end was set, a later one does not
count, and what is left, the drain log and its holds, is in Spanner.

The stopped lease stays reserved until an operator has looked. The archive
deletes nothing that it has. But its own subscription keeps a message for 31
days too, so what it could not take in that time is not there either. What to do
with a lease that a refill does not take is a person's decision, as the design
has it.

- An owner admits on a lease for an hour at most, and a lease is closed some
  hours after its grant. One that is 25 days old is always a fault.
- The age is `tr_lease.granted_at`, which the refill's change adds. An expiry
  says nothing about it, since an owner can renew a lease that has holds.
- **A lease without `granted_at`** was granted before that column, and nothing
  tells its age. It is stopped at once.
- So this ships only when one count says that every open or draining lease has
  `granted_at` and is younger than 25 days. The nodes that run now are replaced
  before that, and their leases closed. Then no lease has an end that was set
  too late either.
- While some nodes run the release before, those judge an old lease as today. An
  auditor there keeps to a stop that is stored, but an owner there can still
  renew its own old lease and reap a hold of it. So the rule is whole once every
  node runs it.

## 5. Part two: what the second cell must meet

### In the code

1. **A node's region decides its cell.** `-region` gives the topics, the
   subscriptions and the publishing endpoint by one rule in the code:
   us-central1 keeps its names, any other region's end in the region
   (`settlelog.Names`, and `settlelog.Endpoint` for the endpoint). The refill
   command goes by its lease's region for the archive that it reads
   (`settlelog.Archive`). The unit still names the topics and the subscriptions,
   as those that Terraform made for the node's region. A node whose
   address is not in its region's subnet range (`-region-range`) does not start.
2. **A node sees its own cell's members.** The member table has no region, so a
   node is told its own cell's address range (`-region-range`) and drops the rows
   outside it as it reads them. Owners and peers then need no change. A node
   without the setting sees every row, as with one cell.
3. **A lease is fenced, audited, drained and closed in its own region.** The
   scan for expired leases takes the region into its statement, as the scan for
   draining ones has it, so that neither cell fences the other's leases or
   fills the other's page. An auditor books nothing of a lease of another
   region, leaves its records in the log, and pages. A read of one lease by its
   key is not bound by this: a front door that takes a terminal, the drain
   log's append and the stager of records all read leases of either region.
   A node with `-region-range` opens its own region's topics and subscriptions
   and no others, or does not start. A subscription that was made on the other
   cell's topic has its name right, and would leave its own cell's records
   unread. So such a node that runs the auditor also asks Pub/Sub which topic
   each of its two subscriptions reads, and does not start unless they are the
   two that it publishes to, and unless the settle log's has message ordering
   (`settlelog.Reads`): an auditor books a lease's records in their order. Its
   account has to be allowed to ask. A subscription keeps its topic and its
   ordering for good; one that is made again under its name while the node runs
   is not asked about until the next start.

   **A subscription is not made again by hand while its cell has leases.** The
   new one has only what is published from then on. An auditor that reads it
   can take a lease whose records all came before for one that has none, and
   close it without its charges. That is so with one cell too.
4. **The two audits that look at the whole database run in one cell**, the first
   of the configured ones: the fleet audit and the record comparison, each a
   setting of the node's (`-fleet-audit`, off unless set, and
   `-compare-records`, which the second cell's nodes have to be given as
   `false`). They stop while that cell is lost, and an alert says so. The sweep
   that retires authorizations and the one that cleans up after it stay with
   every auditor of both cells, as with every auditor of one today: retiring is
   one guarded transaction for each lease, the cleanup only deletes what has
   retired, twice does what once does, and nothing stops with a cell.
   Finishing a pack whose work is not done stays with both too: either finishes
   the other's.
5. **A terminal or heartbeat whose owner is in the other cell** is sent to it
   once, over the network that both share, and through no peer. When that fails
   it is evidence of nothing: no lease is revoked for it and no front door
   withdraws. The terminal goes to the drain log, except for one kind that goes
   to no drain log today either: a settle that names an endpoint the catalog no
   longer lists, which its owner alone can check. That one fails, and the
   gateway sends it again.
6. **A node that cannot publish withdraws**, as one that cannot reach the
   owners does today: its member row says so until a publish succeeds. Its
   health check fails as well, for either reason. That covers the settle log and
   the record topic, each by its own calls: a topic is lost once the calls of two
   leases, or of two requests, have failed that both began after the last call
   that was answered. A record too large for a request is not sent, and counts for
   neither, nor is one whose time was over before its call. While a topic is lost
   the node publishes a marked message to it every two seconds, one at a time:
   one that is not answered may take five seconds to fail, and the next follows
   at once. Both
   subscriptions acknowledge it and hand it to no one, and an answer brings it back.
   So the balancer and Python both leave the node, and the others give its
   shards to owners that can publish. Until they have, its own owner answers
   what they send it that it has no room, and the node revokes no lease. Only a node with `-region-range` does so:
   with one cell, a fault of the topics leaves every node, and the work has
   nowhere else to go. The range is given only once every node of the cell has
   a release with this rule: an older auditor or stager takes a marked message
   for a record that it cannot place, and pages. Python also takes an answer that says a
   publish failed for a failure of that front door, and asks the next. It keeps
   its list of front doors for up to 30 seconds, and for longer while it cannot
   read the member table. When a whole cell withdraws, a call in that time can
   spend both its tries there. A node that has withdrawn still takes a settle,
   and answers it once its publish goes through. With neither of the two so,
   the answer is that the settle failed, which the deploy's gate tells apart
   from two nodes that do not answer at all.
7. **Two settings, and not one.** *Which edge admits* is in the policy of each
   region, and us-east4's allows its own edge from the first day. That lets
   nobody in by itself: until step 10 no balancer leads to that edge. A machine
   or service on our own network can open its port, as it can that of
   us-central1's edge: the firewall closes the billing port alone
   (`infra/fastpath_door_firewall.tf`). Its own health aside, what the edge
   answers by itself has to bring the gateways' internal token, and an authorize
   the signature of a verified gateway too. The rest it passes on to its
   region's Python, which asks for the same as ever. *Which cells
   Python asks* is a list, its own region's first: `TR_FASTPATH_CELLS`, each
   cell a region and the range of its nodes' addresses, on every region's
   routers and on the settle drain. A Python whose region is in the first
   setting, but has no cell in the list, takes its ordinary way for a new
   request, and still asks the listed cells what a lease decides. A cell on
   trial is not in the list, and taking it out is how its nodes stop getting
   work from Python. With an empty list there is one cell, and every serving
   member is of it: a node on trial too. So the list names us-central1 in every
   region, and on the settle drain, before us-east4 has a node. A cell joins the
   list before the balancer sends to it: its own region's routers then ask its
   front doors first. A test holds that every region that the balancer sends to
   is in the list. Section 7 has how a cell leaves both.

### In Terraform

- The nodes of both cells are entries of the one resource, with one startup
  script and one set of money settings, flags and release. What differs by
  region is computed from the zone (`local.fastpath_cells`,
  `infra/fastpath_second_region.tf`).
- us-east4 gets its topics, subscriptions, archives and grants
  (`infra/fastpath_second_region.tf`) and a NAT gateway
  (`infra/fastpath_second_region_nat.tf`), as new resources. The live ones keep
  their names: an apply refuses to delete.
- The edge of us-east4's nodes has us-east4's Python as its upstream, with the
  snapshot and the policy of `gcp/us-east4`.
- The billing port's firewall rules name us-central1's range. They get both.
- The release bucket is in us-central1. The release job writes a second one in
  us-east4, after the first, and a node reads the one of its region.

### Settings while a cell is out of reach

A machine keeps the script and the settings that it was made with, and a
process that was cut off goes on with them when the link is back. Two
processes with unlike allowances grant by unlike limits, and one without
`-write-settles` finishes a marked pack wrongly. Terraform cannot see either.
So:

- A change of a money setting or a flag, in either cell, starts only when every
  node of both cells answers with its release and its running settings, and it
  is done only when every one of them answers with the new ones.
- While a cell cannot be reached, none is made, and the other cell moves by one
  release at most, which has to run beside the one before as always.
- If one has to be made all the same, the lost cell's machines are **deleted**
  first, through Google's API, and read as gone. Stopped is not enough: a
  machine that starts again runs the release and the settings on its disk
  before its script has replaced them. A node keeps nothing that the log and
  the database do not have.

### The balancer

us-central1's groups are its **preferred** backends, and us-east4's are not:
Google's global balancer fills the preferred ones first and sends on what is
above their capacity. Its documentation does not say what it does when every
preferred backend is unhealthy. **That is measured before anything rests on
it**, on a backend service of its own that no customer's request reaches.

Overflow is harmless to money: the workspace has leases in both cells for a
while.

## 6. How the second cell is known to work

- **Every minute**, each node of us-east4 runs `loadgen -check` (from its own
  systemd timer, `fastpath-check.timer`, starting `fastpath-check.service`)
  against that node's own front door and its own edge. The node already carries
  `loadgen`, the audits already know its requests
  (`fastpath/internal/auditor/compare_record.go`, `load`), and it uses the
  internal test workspace of `docs/runbooks/fastpath-p1.md`
  (`fastpath-synthetic`, named in `scripts/deploy/fastpath_lists.sh`). One after
  the other, it sends: a stream (an authorize with the open heartbeat declared,
  two heartbeats a second apart that ask as the edge's do, and a settle), a
  request that does not stream (an authorize and a refund), and `GET
  {edge}/health`, which the edge passes to us-east4's router. Estimates are a
  few micro-credits so a day of checks costs next to nothing. Each answer has to
  be one that the edge could use, and come in its own call's time: a lease and a
  time that it ends, which every later call states as a marked request's row does,
  a deadline that a heartbeat won with the hold that the owner recorded for it, a
  settle's own digest. The workspace has one shard, so
  of two nodes the one that does not own it asks the other. The check does not
  sign requests as a gateway and holds no token: only an attested gateway has a key
  that the edge accepts, and a key made for a test would take that away. What
  the edge itself decides is therefore not checked here; the edge's own answers
  are first seen once the balancer leads there (steps 10 and 11), with the same
  release and the same code that the first region runs. An alert (`TR Fast path: second region cell
  check silent`) pages when no node of us-east4 has written a passing line for
  fifteen minutes, while the existing alerts on the whole database and both
  regions' subscriptions watch booking, auditing and closing. The check runs
  beside `fastpath.service`: it is set up once that has started, and whatever
  fails in it leaves the node serving.
- **On planned days** the preference is turned around, and us-east4 takes every
  new request for some hours. The leases in us-central1 drain meanwhile. The
  way back is to turn it round again. This is the operator's to start.
- **Before the first of them**, a load run against us-east4's edge alone, at
  the rate that us-central1 was shown to carry.

## 7. When things fail, with both cells

| What is lost | What happens |
|---|---|
| One node | as today, inside its cell |
| Every node of us-central1 | the balancer takes them out after some 13 s and goes to us-east4. Until then a gateway's retry goes to Python. Terminals of the lost leases go to the drain log. New nodes in another zone read the log on |
| us-central1's Pub/Sub alone | its nodes withdraw (rule 6), and the same follows |
| us-central1 whole | the same, and its log is out of reach too: its leases wait, as section 3 says |
| The link between the regions | new requests go on. Terminals for the other cell go to the drain log, and a stream whose owner cannot be reached is stopped |
| us-east4 | on a normal day, new requests go on, and there is no second cell until it is back. Streams that it still had, after a planned day or an overflow, stop |
| Spanner | as today, and in both. New admission stops within seconds, when the nodes' copy of the workspaces' switches is too old |

**Streams that were open** in a lost cell stop at their next heartbeat, as when
one node dies, and are charged for what they used.

**Charges in the drain log are booked late**: the lease's own auditor books
them once it is back. Until then the customer's usage lacks those minutes.

**When us-central1 comes back**, its nodes turn healthy and the balancer
prefers them again. An owner whose process lived on may still have its leases,
and goes on with them. One that started again asks for new ones. If it was
away for weeks, section 4 stops what is too old to judge.

**A cell that is given up** stops in this order: out of the balancer, and then
out of Python's list, since a router whose own cell is listed admits there; the
timer of each node's own check, which else asks for a lease every minute (the
deploy runbook, "The second region's check"); then a wait until no router can
still have it in its memory, and its front doors have had no request, terminals
for the other cell's leases among them; no new grant; every one of its leases
**closed**; its records staged to the last. Only then do its auditors and stager
stop. A record that a front door published there may be the one that the other
cell's work waits for. The last node can still leave a message in each of its two
subscriptions that nothing reads then; the same section of the runbook says how that is
seen and cleared.

## 8. What must be shown

- With one cell configured, a node does what it did before: the same names, the
  same members, the same owner for every key, the same jobs.
- Each rule of section 5 and the age of section 4 by a test that fails without
  it.
- On the emulators, two cells on one database, with a clock that the test
  holds: the first cell is lost at each step of a request's life, and with
  shortfalls that were not yet booked; the second goes on; the first comes back
  at once, later, and after 31 days with ticks still queued. In the end no
  authorization has two outcomes; each has the charge of a run without the
  loss, or is one that section 3 or 4 names; and no grant took the design's
  exposure past the allowance.
- No new model: `LeaseLifecycle` has a second owner hold a lease of its own,
  and nothing changes in how one is granted, drained or closed. Section 4 only
  stops a lease as a gap does, and keeps a renewal from being made.

## 9. The steps

| Step | What | Before it | The way back |
|---|---|---|---|
| 1 | The gateways' retry that goes around the nodes, on GCP, AWS and Azure | merged; the rollouts | the release before |
| 2 | The stop by age, the refusal in `Renew`, and the page | the refill's column, and the count of section 4 | the release before |
| 3 | An intent of a leased request is not given up while its lease is undecided | a review of the tries that count | the release before |
| 4 | The runbook for Python's two backends and the outbox's schedule, each tried once | 1, 3 | the commands that put it back |
| 5 | Section 5's code, with one cell configured | a full review of each change | the release before |
| 6 | The hourly gates, `close_off.py` and the alerts take cells. The firewall and the second release bucket | 5 on every node, read from each process | nothing uses them yet |
| 7 | us-east4's topics, archives, grants and NAT gateway | 6 | empty, they cost next to nothing |
| 8 | The first node there, and then the second: in no backend, and not in Python's list. Each node runs the minute check of section 6 against its own front door and edge, and the silence alert turns on from the node map; us-east4's policy lets its edge admit. Step 9 waits until Monitoring has a point of that alert's metric from after it was switched on | 7, a pinned release whose `loadgen` takes `-check`, the two policies below, and the rule below | the cell is given up as section 7 says |
| 9 | The load run | a week of 8 with nothing paged | stop it |
| 10 | us-east4 in Python's list; and, once every region's routers and the settle drain have it, in the edge's backend, not preferred | 9, and the balancer's behaviour measured | out of both, the backend first |
| 11 | The first planned day | a week of 10 | turn it round |

Step 7 may come before 5 and 6 are on every node: nothing reads or writes what it
makes until a node there starts, and that is step 8.

**Before a node of the second cell is made**, since it finishes the other
cell's packs from its first minute: every node of the first cell answers with
the release and the settings that the script renders now, and a test shows that
what the script renders for the two cells differs in the region's facts alone
(`tests/test_fastpath_region_nodes.py` runs the script for a node of each).
The new node's own answer is read as well, but that comes too late to be the
only check.

**Two policies page when nothing is compared**, `TR Fast path: no settle
compared` and `TR Fast path: no heartbeat compared`, and each sums the points of
the nodes in every region of `local.fastpath_edge_regions` together, by their
zones (`monitoring.regex.full_match`). Each pages only while the edge has all of
its route, when nothing at all is compared in any of those regions for about
twelve hours. The check of section 6 gives neither a point, since its requests
are no gateway's and the edge compares none of them, and a region outside
`local.fastpath_edge_regions` cannot keep them quiet. From step 10 on the
balancer can send to both regions, so what either of them compares keeps the
twelve-hour absence policy quiet. A second pair of policies, `TR Fast path: settles answered
and none compared` and `TR Fast path: heartbeats answered and none compared`,
follows the traffic per region: a region pages when over the last twelve hours it
answered more than 2,000 settles, or 20,000 heartbeats, and compared none of them
(`fastpath_settle_answered` and `fastpath_heartbeat_answered`, extracted from
`ends`). The heartbeats' number is the larger one because the hundredth is chosen
by authorization: a stream's heartbeats are all held back or none is. A quiet
region stays under both and does not page, while a busy one that stops comparing
does. With no traffic anywhere, only the twelve-hour absence policy speaks.

The hourly gates, a counted day and the edge's report (`fastpathwatch edge`)
read the lines of us-central1's nodes alone, by their zone. The hourly gate also
names the nodes that it expects, and refuses a line of any other. The counted
day has no such list: it takes every node whose lines it is given, so there the
zone in the read is all that keeps the other cell's out. From step 10 on the
balancer can send to both cells. The reads then take both, and the gate's list
names the nodes of both.

Steps 1 to 4 are worth doing whatever becomes of the rest. Steps 5 to 8 go on
beside the first cell's own rollout, since none of them gives the second cell a
customer's request. Two things still do not change at once: no node of the first cell
is replaced while a size of that rollout is being counted, and step 10 waits until
the rollout is done.

## 10. Not decided here

- **A cell in Europe for European customers.** It is the one way to answer them
  faster, and needs a customer's home to be chosen and moved. Cells are how it
  would be built.
- **Both cells busy at once, by a share of the customers.** It would use the
  second one's machines, and would need that same choice.
- **AWS and Azure** stay on Python (decision 6). Their gateways come through
  the same balancer.
