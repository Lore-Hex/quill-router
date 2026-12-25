# The fast path when a region is lost

Status: proposed. Nothing here is built. The nodes, the settle log and the
archives are in us-central1 alone.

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

When the nodes are gone, a gateway's first attempt fails at once, and its
retries go to `/v1` and the same path, which never leads to the nodes. For an
authorize that is Python in any region. The rest needs these:

| What | Today | What it gets |
|---|---|---|
| Front doors, as Python sees them | every row that says `serving`, though the node be dead, and two tries a call | those with a recent heartbeat first, and a skipped one takes no try |
| Retried settles, every refund, 99 of 100 heartbeats | one backend with us-central1's Python alone | below |
| The settle outbox | one worker, and a scheduler behind it, both in us-central1. Without them a settle that Python has accepted is not booked | the same worker in us-east4 as well, always on. The rows are claimed with a lease, and two workers overlap at every deploy already. Its health row has one writer today, which the change must settle |
| The deploy watchdog | cannot tell what a backend of two regions served, and drops what it cannot match with Terraform | reads the region that each request's log names |
| Terraform | its state is in us-central1 | the way back in an outage is a `gcloud` command in a runbook, not an apply |

**The terminals' backend** stays with us-central1 on a normal day: settles
that us-east4 took were measured to be several times slower, and from Europe
most failed. So there are two steps.

1. **By hand, now:** a runbook with the one command that gives the backend
   us-east4's Python in place of us-central1's, the command that puts it back,
   and how to tell that it is time. It is tried for an hour on a quiet day. The
   trial is a Terraform change and its revert, so that no other apply undoes it
   part way, and it reads the times of the requests that this backend served,
   not of all settles. The watchdog's change comes before it.
2. **By itself, later:** both regions in the backend, with the balancer's
   outlier detection to leave the one that fails. A serverless backend has no
   health check, and the balancer picks the nearest region, so us-east4 would
   then take its own gateways' share every day. That is worth it only once the
   nodes answer settles and heartbeats, and this backend carries retries and
   refunds.

### What part one does not save

- **The requests that were open on a lease.** A marked row's settle is decided
  by its lease, and Python can only ask a front door. With none left it answers
  503 and keeps nothing, and the gateway's copy ends with its retries. Such a
  request is charged at its last heartbeat when the region is back, or not at
  all. The design names this loss (4.8). It is what was open at one moment, and
  nothing after. The second cell's front doors take most of it: they write such
  a settle to the drain log.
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

**So the store's ordinary commit refuses a lease that was granted 25 days ago
or more**, by Spanner's clock, and the auditor pages. It is one more refusal
beside those for a gap and for a closed lease, in the same transaction. No tick
gets past it, however old, and nothing irreversible is decided. The lease stays
reserved until an operator has looked. A refill has its own rule for age, and
is not refused.

- An owner admits on a lease for an hour at most, and a lease is closed some
  hours after its grant. One that is 25 days old is always a fault.
- The age is `tr_lease.granted_at`, which the refill's change adds. An expiry
  says nothing about it, since an owner can renew a lease that has holds.
- **A lease without `granted_at`** was granted before that column. It is
  judged as today until 25 days after the column came, by a date in the code,
  and refused from then on.
- The release before does not have the rule. Going back to it is safe only
  while no lease is refused for its age, which `fastpathctl` says.

## 5. Part two: what the second cell must meet

### In the code

1. **A node's region decides its cell.** `-region` gives the topics, the
   subscriptions and the publishing endpoint by one rule in the code:
   us-central1 keeps its names, any other region's end in the region. The unit
   no longer names them. A node whose address is not in its region's subnet
   range does not start.
2. **A node sees its own cell's members.** The member table has no region, so a
   node is told the cells' address ranges and drops the rows outside its own as
   it reads them. Owners and peers then need no change.
3. **What reads leases reads its own region's.** The scan for expired leases
   takes the region into its statement, as the scan for draining ones has it,
   so that neither cell fences the other's leases or fills the other's page.
   An auditor refuses a lease of another region, and pages.
4. **The jobs that look at the whole database run in one cell**, the first of
   the configured ones: the fleet audit, the record comparison, the sweep that
   retires authorizations and the one that cleans up after it. They stop while
   that cell is lost, and an alert says so. Finishing a pack whose work is not
   done stays with both: either finishes the other's.
5. **A terminal or heartbeat whose owner is in the other cell** is sent to it
   once, over the network that both share, and through no peer. When that fails
   it is evidence of nothing: no lease is revoked for it and no front door
   withdraws. The terminal goes to the drain log.
6. **A node that cannot publish withdraws**, as one that cannot reach the
   owners does today: its member row says so, and its health check fails, until
   a publish succeeds. That covers each topic it needs. So the balancer and
   Python both leave it. Python also takes an answer that says a publish failed
   for a failure of that front door, and asks the next.
7. **Python has a list of the cells it may use**, its own region's first. It is
   the same setting as the regions whose edge may admit. A cell that is on
   trial is not in it, and taking a cell out of it is how its nodes stop
   getting work from Python.

### In Terraform

- The nodes of both cells are entries of the one resource, with one startup
  script and one set of money settings, flags and release. What differs by
  region is computed from the zone.
- us-east4 gets its topics, subscriptions, archives, grants and a NAT gateway,
  as new resources. The live ones keep their names: an apply refuses to delete.
- The edge of us-east4's nodes has us-east4's Python as its upstream, with the
  snapshot and the policy of `gcp/us-east4`.
- The billing port's firewall rules name us-central1's range. They get both.
- The release bucket is in us-central1. The release job writes a second one in
  us-east4, and a node reads the one of its region.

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
- If one has to be made all the same, the lost cell's machines are stopped
  first, through Google's API, and read as stopped.

### The balancer

us-central1's groups are its **preferred** backends, and us-east4's are not:
Google's global balancer fills the preferred ones first and sends on what is
above their capacity. Its documentation does not say what it does when every
preferred backend is unhealthy. **That is measured before anything rests on
it**, on a backend service of its own that no customer's request reaches.

Overflow is harmless to money: the workspace has leases in both cells for a
while.

## 6. How the second cell is known to work

- **Every minute**, a small program in us-east4 sends its nodes a few requests
  of our own test workspace through their edge: an authorize, heartbeats, a
  settle, a refund. The cell admits, books, audits and closes, and an alert
  says when it has not.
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
away for weeks, section 4 holds what is too old.

**A cell that is given up** stops in this order: out of the balancer and out of
Python's list; then a wait until no router can still have it in its memory, and
its front doors have had no request, terminals for the other cell's leases
among them; no new grant; every one of its leases **closed**; its records
staged to the last. Only then do its auditors and stager stop. A record that a
front door published there may be the one that the other cell's work waits for.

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
  keeps a commit from being made.

## 9. The steps

| Step | What | Before it | The way back |
|---|---|---|---|
| 1 | The gateways' retry that goes around the nodes, on GCP, AWS and Azure | merged; the rollouts | the release before |
| 2 | Python asks the front doors with a recent heartbeat first | | the revert |
| 3 | The commit's refusal by age, and its page | the refill's column | the release before, while no lease is refused |
| 4 | The settle outbox's worker in us-east4 as well | a review of two workers at once | delete the second |
| 5 | The watchdog reads regions from the log. Then the runbook for the terminals' backend, tried once | 1, 4 | the revert, or the second command |
| 6 | Section 5's code, with one cell configured | a full review of each change | the release before |
| 7 | The hourly gates, `close_off.py` and the alerts take cells. The firewall and the second release bucket | 6 on every node, read from each process | nothing uses them yet |
| 8 | us-east4's topics, archives, grants and NAT gateway | 7 | empty, they cost next to nothing |
| 9 | The first node there, and then the second: in no backend, and not in Python's list. The program of section 6 | every node of both cells answers with the same release and settings | the cell is given up as section 7 says |
| 10 | The load run | a week of 9 with nothing paged | stop it |
| 11 | us-east4 in the edge's backend, not preferred, and in Python's list | 10, and the balancer's behaviour measured | out of both |
| 12 | The first planned day | a week of 11 | turn it round |

Steps 1 to 5 are worth doing whatever becomes of the rest. Part two starts when
the first cell's own rollout is done, so that two things do not change at once.

## 10. Not decided here

- **A cell in Europe for European customers.** It is the one way to answer them
  faster, and needs a customer's home to be chosen and moved. Cells are how it
  would be built.
- **Both cells busy at once, by a share of the customers.** It would use the
  second one's machines, and would need that same choice.
- **AWS and Azure** stay on Python (decision 6). Their gateways come through
  the same balancer.
