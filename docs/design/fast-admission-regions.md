# The fast path when a region is lost

Status: proposed. Nothing here is built. The nodes, the settle log and the
archives are in us-central1 alone.

This builds on section 4 of
[`fast-admission-and-batched-settlement.md`](fast-admission-and-batched-settlement.md)
("the design" below), "When an owner's region is lost" among it, and on
decision 10 of [`fast-admission-terminals.md`](fast-admission-terminals.md):
one billing region per customer.

## 1. The decision

1. **First, Python alone survives the loss of us-central1.** It runs in four
   regions already. A few routes and tools still end in us-central1, and
   section 3 frees them. This is small, and today's load needs no more.
2. **Then a second cell of nodes in us-east4**, for the load that Python could
   not carry. A cell is everything of the fast path in one region: nodes,
   settle log, records, archives, auditors. **The two share the database and
   nothing else.** No node owns, audits or judges anything of the other cell.
3. **One cell takes the new requests at a time.** The load balancer prefers
   us-central1 and goes to us-east4 when us-central1 has no healthy node.

**No change to Spanner:** no table, no column, no node.

### Why cells, and not one fleet over two regions

The first version of this note gave each workspace a home in one of two
regions of one fleet. Its review found fourteen ways to go wrong, most of them
from nodes of two regions working on the same things: a log read by the other
region's auditor, a cut link that has each side revoke the other's healthy
leases, one node's setting that decides for both. In a cell, the code that
picks owners, peers and single jobs is the code that runs today, and sees its
own nodes alone.

What it costs: the second cell is idle on most days. Section 6 has it work
every minute all the same, and carry everything on planned days.

## 2. What holds already

- **Leases do not rest on who owns a workspace** (the design, 4.3). Two owners
  hold two leases, and neither can spend the other's. So a workspace may have
  leases in both cells while the traffic moves.
- **A grant counts every lease of the workspace**, wherever it is, in one
  transaction (`store.Grant`): what is still allocated, and the open holds. The
  tier's allowance bounds that sum. It does not bound what was spent and booked
  already, and an overrun that the auditor has not booked is not in it yet.
- **A terminal names its lease and its owner.** A front door that cannot reach
  the owner writes the terminal to the drain log, which is a Spanner table.
- **A lease has a region**, and only that region's ticker and auditor close it.

What the drain log does not take, today with one node lost as well: a settle
whose full record the front door could not publish first, and a settle of a
stream with the second mark whose endpoint has left the catalog
(`frontdoor.go`, `appendTerminal`). Nothing here makes these more likely, and the second
mark is given to nobody yet.

## 3. Part one: Python survives without us-central1

When the nodes are gone, a gateway's first attempt fails at once, and its
retries go to `/v1` and the same path, which never leads to the nodes. For an
authorize that is Python in any region. The rest ends in us-central1:

| What | Today | What it needs |
|---|---|---|
| Retried settles, every refund, 99 of 100 heartbeats | one backend with us-central1's Python alone | below |
| The fast path's front doors, as Python sees them | every row that says `serving`, though the node be dead for days, and two tries a call | the rows whose heartbeat is recent at the time of the read |
| The deploy watchdog | cannot tell what a backend of two regions served | reads the region that each request's log names |
| Terraform | its state is in us-central1 | the way back in an outage is a `gcloud` command in a runbook, not an apply |

**The terminals' backend** stays with us-central1 on a normal day: settles
that us-east4 took were measured to be several times slower, and from Europe
most failed. So there are two steps.

1. **By hand, now:** a runbook with the one command that gives the backend
   us-east4's Python in place of us-central1's, the command that puts it back,
   and how to tell that it is time. Tried once on a quiet day, for an hour, with
   the settles' times read.
2. **By itself, later:** both regions in the backend, with the balancer's
   outlier detection to leave the one that fails. A serverless backend has no
   health check, and the balancer picks the nearest region, so us-east4 would
   then take its own gateways' share every day. That is worth it only once the
   nodes answer settles and heartbeats, and this backend carries retries and
   refunds.

**What is held.** The lost cell's leases stay reserved until its log is read
again. An owner asks for about a minute of a workspace's spending at a time,
ten dollars at most in one lease, so that is a customer's last minutes and its
open requests. It is released or charged when the region is back. A customer
that this leaves too little for a request is refused by today's rules for money
that leases hold, with 503 where the balance outside the floor would pay.

## 4. A lease that is too old to judge

This is a fault of today's design, with one region too. A settle that the log
acknowledged is gone after 31 days unread. If the auditor then comes back, the
next tick finds no gap, because nothing later is there to show one, and the
lease closes without that charge. The design leaves it to an operator to
notice. A machine that starts by itself does not wait for one.

**So no ticker ticks a lease that is 25 days old, and it pages.** An owner
retires a lease within an hour of its grant, so one that old is always a
fault. It stays reserved until an operator has looked. The age is from
`tr_lease.granted_at`, which the refill adds; a lease without it is judged by
its expiry.

## 5. Part two: the second cell

### What the code gets

1. **A node's region decides its cell, and everything of the cell follows from
   it.** `-region` gives the topics, the subscriptions and the publishing
   endpoint by one rule in the code: us-central1 keeps its names, any other
   region's end in the region. The unit no longer names them. A node whose
   address is not in its region's subnet range does not start.
2. **A node sees its own cell's members.** The member table has no region, so
   a node is told the address ranges of the cells and drops the rows outside
   its own as it reads them. Owners, peers, `fleet-audit` and `record-compare`
   then need no change.
3. **An auditor refuses a lease of another region**, and pages. With rule 1
   none reaches it. This is the lock behind that door.
4. **A terminal or heartbeat whose owner is in the other cell** is sent to it
   once, over the network that both share, and through no peer. When that fails
   it is evidence of nothing: no lease is revoked for it and no front door
   withdraws. The terminal goes to the drain log.
5. **A node that cannot publish is unhealthy** to the balancer, once its
   publishes have failed for some seconds and until one succeeds. Today such a
   node stays in and refuses each settle. With one cell the gateway then
   retries at Python, which needs no log.
6. **Python uses the front doors of its own region's cell**, and those of the
   other when its own has none alive.

The sweep of packs whose work is not done stays as it is, over both cells:
either finishes the other's. That is safe only between equals (below).

### What Terraform gets

- The nodes of both cells are entries of the one resource, with one startup
  script and one set of money settings, flags and release. What differs by
  region is computed from the zone. **So two cells cannot be set differently by
  Terraform**, and what a node really runs is compared before it may join
  (section 7).
- us-east4 gets its topics, subscriptions, archives, grants and a NAT gateway,
  as new resources. The live ones keep their names: an apply refuses to delete.
- The edge of us-east4's nodes has us-east4's Python as its upstream, with the
  snapshot and the policy of `gcp/us-east4`, and that region among the pilot
  regions. Without the last, its nodes would pass every request on.
- The billing port's firewall rules name us-central1's range. They get both.
- The release bucket is in us-central1. The release job writes a second one in
  us-east4, and a node reads the one of its region.

### The balancer

us-central1's groups are its **preferred** backends, and us-east4's are not:
Google's global balancer fills the preferred ones first and sends on what is
above their capacity. Its documentation does not say what it does when every
preferred backend is unhealthy. **That is measured before anything rests on
it**, on a backend service of its own that no customer's request reaches.

Overflow is harmless: the workspace has leases in both cells for a while.

## 6. How the second cell is known to work

- **Every minute**, a small program in us-east4 sends its nodes a few requests
  of our own test workspace: an authorize, heartbeats, a settle, a refund. The
  cell admits, books, audits and closes, and an alert says when it has not.
- **On planned days** the preference is turned around, and us-east4 takes every
  request for some hours. Both cells are healthy, so nothing is lost: new
  requests get leases in us-east4, and those in us-central1 drain. The way back
  is to turn it round again. This is the operator's to start.
- **Before the first of them**, a load run against us-east4 alone, at the rate
  that us-central1 was shown to carry.

## 7. When things fail

| What is lost | What happens |
|---|---|
| One node | as today, inside its cell |
| Every node of us-central1 | the balancer takes them out after some 13 s and goes to us-east4. Until then a gateway's retry goes to Python. Terminals of the lost leases go to the drain log. New nodes in another zone read the log on |
| us-central1's Pub/Sub alone | its nodes turn unhealthy (rule 5), and the same follows |
| us-central1 whole | the same, and its log and its Python are gone too: section 3 |
| The link between the regions | nothing on a normal day, when one cell has all the work. While traffic moves, terminals for the other cell go to the drain log, and a stream whose owner cannot be reached is stopped |
| us-east4 | nothing: an alert, and no second cell until it is back |
| Spanner | as today, and in both. New admission stops within seconds, when the nodes' copy of the workspaces' switches is too old |

**Streams that were open** in a lost cell stop at their next heartbeat, as when
one node dies, and are charged for what they used.

**Charges in the drain log are booked late**: the lease's own auditor books
them once it is back. Until then the customer's usage lacks those minutes.

**When us-central1 comes back**, its nodes turn healthy and the balancer
prefers them again. An owner whose process lived on may still have its leases,
and goes on with them. One that started again asks for new ones. If it was
away for weeks, section 4 holds what is too old.

**A cell that is given up** closes before it goes: out of the balancer, no new
grant, and then its auditors and stager stay until every one of its leases is
**closed** and its records are staged. "Owns no open lease" is enough for one
node among others, not for the last.

## 8. What must be shown

- With one cell configured, a node does what it did before: the same names, the
  same members, the same owner for every key. The old functions stay in the
  tests for this.
- Each rule of section 5 and the age of section 4 by a test that fails without
  it.
- On the emulators, two cells on one database, with a clock that the test
  holds: the first cell is lost at each step of a request's life, and with
  shortfalls that were not yet booked; the second goes on; the first comes back
  at once, later, and after 31 days. In the end no authorization has two
  outcomes; each has the charge of a run without the loss, or is one that
  section 2 or section 4 names, held and paged; and no grant ever took what is
  allocated and held past the allowance.
- No new model: `LeaseLifecycle` has a second owner hold a lease of its own,
  and nothing changes in how one is granted, drained or closed. Section 4 only
  keeps a tick from being sent.

## 9. The steps

| Step | What | Before it | The way back |
|---|---|---|---|
| 1 | The gateways' retry that goes around the nodes, on GCP, AWS and Azure | merged; the rollouts | the release before |
| 2 | Python takes only front doors that are alive | | the revert |
| 3 | The runbook for the terminals' backend, tried once | 1 | its second command |
| 4 | No tick for a lease that is too old | the refill's column | the release before |
| 5 | Section 5's code, with one cell configured | a full review | the release before |
| 6 | Every node runs it, read from each one's process | 5 | as any release |
| 7 | The hourly gates, `close_off.py`, the watchdog and the alerts take cells. The firewall and the second release bucket | 6 | nothing uses them yet |
| 8 | us-east4's topics, archives, grants and NAT gateway | 7 | empty, they cost next to nothing |
| 9 | The first node there, and then the second, in no backend. The program of section 6 | **the command lines of all nodes of both cells are compared**: release, writers, envelope keys, money settings | the cell is given up as section 7 says |
| 10 | The load run | a week of 9 with nothing paged | stop it |
| 11 | us-east4 in the edge's backend, not preferred; its region a pilot region | 10, and the balancer's behaviour measured | its groups leave the backend |
| 12 | The first planned day | a week of 11 | turn it round |

Steps 1 to 4 are worth doing whatever becomes of the rest. Part two starts when
the first cell's own rollout is done, so that two things do not change at once.

## 10. Not decided here

- **A cell in Europe for European customers.** It is the one way to answer them
  faster, and needs a customer's home to be chosen and moved. Cells are how it
  would be built.
- **Both cells busy at once, by a share of the customers.** It would use the
  second one's machines, and would need that same choice.
- **AWS and Azure** stay on Python (decision 6). Their gateways come through
  the same balancer.
