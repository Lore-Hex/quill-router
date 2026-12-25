# The fast path in more than one region

Status: proposed. Nothing here is built. The nodes, the settle log and the
archives are in us-central1 alone.

This says how a second region joins, what happens when one is lost, and what
has to be true before each step. It builds on section 4 of
[`fast-admission-and-batched-settlement.md`](fast-admission-and-batched-settlement.md)
("the design" below) and on decision 10 of
[`fast-admission-terminals.md`](fast-admission-terminals.md): one billing
region per customer.

## 1. What it is for

1. **The loss of us-central1 does not stop admission.** Today every node is
   there. Without them an authorize falls to Python, which has other regions,
   and a settle that Python answers has only us-central1's Python.
2. **No charge is lost and none is booked twice**, whatever is lost, for how
   long, and in whatever order it comes back.
3. **The way there is small steps, each with a way back**, and the second
   region is in use every day. One that waits for a disaster is not known to
   work.

It is not for speed in Europe or for more requests a second. One region of
nodes carries the target of the load runs. Section 9 says what comes later.

**No change to Spanner:** no table, no column, no node.

## 2. What is there already

- **Correctness does not rest on who owns a workspace** (the design, 4.3). A
  lease is money reserved for one owner. Two owners of one workspace hold two
  leases, and neither can spend the other's.
- **A workspace's exposure is counted over all regions.** A grant reads every
  lease of the workspace in one transaction (`store.Grant`), so the trust
  tier's allowance is one sum, wherever the leases are.
- **A terminal names its lease and its owner.** A front door in any region can
  take it. When the owner does not answer, it writes the terminal to the drain
  log, which is a Spanner table, and the charge is safe there.
- **A lease has a region**, and the region's auditor ticks and closes it from
  the region's settle log. Pub/Sub keeps a lease's records in order only among
  publishers in one region.
- **The work after a commit has no region.** Every auditor sweeps every pack
  whose work is not done, so a second region finishes the first one's.
- **The load balancer is global.** It sends a request to the nearest region
  with a healthy node, and to another when there is none.

What is missing is in one place: `ring.View.Owner` hashes over every live
owner and knows no region. Nodes in a second region, started today, would take
half of the workspaces, and half of the requests would cross regions.

## 3. A home region for each workspace

**Every node is given the regions, in order, with each one's address range and
its share of the workspaces:**

```
-regions us-central1=10.128.0.0/20,us-east4=10.150.0.0/20
-region-shares us-east4=1
```

- A member's region is the range its address is in. Terraform writes the
  ranges from the subnets themselves, so nobody types them. A node whose own
  address is in no range, or whose `-region` is not that range's, does not
  start.
- A workspace's home is by a hash of its id, as the share of each step of the
  rollout is (`fastpath_shares.share`), with a step number of its own. The
  regions after the first have the shares named; the first has the rest.
- `Owner` picks the home first, and then the owner among the home's live
  owners, as today. **When the home has no live owner, the next region in
  order that has one is the home.**
- All shards of a workspace have the same home. That is decision 10.
- The two jobs that one node does for the fleet (`fleet-audit`,
  `record-compare`) have the first region as their home.
- With one region, or with every other region's share at 0 and one live owner
  in the first, `Owner` answers exactly as it does today.

**Two nodes may disagree for a while**, when a share changes or when one sees
a member that the other does not. Each then sends a workspace to an owner of
its own. That is the case the design allows: two leases, more money reserved
for some seconds, nothing wrong in the books.

### Why not the other ways

- **One ring over both regions, as the code is.** No change at all, but half
  of the requests cross regions for as long as it is so, and a hot workspace's
  shards lie in both.
- **Each region on its own, leases where the request arrives.** No crossing.
  But a customer whose requests arrive in two regions holds two sets of
  leases, and a small balance split in two refuses requests that it could pay
  for. That happened in October with balances split over shards.
- **A region column on the member table.** It says the same as the address
  does. It is a schema change, and an address that said one region while its
  column said another would be one more fault to find.

## 4. A second region's parts

us-east4, because Python runs there, its settles were measured to fit the
durable hand-off, and it is near the database's leader.

| Part | In us-east4 |
|---|---|
| Nodes | two, in two zones, on that region's subnet, sized to carry everything |
| Way out | a NAT gateway: there is none in us-east4 |
| Settle log and record topic | their own, with their own subscriptions |
| Archives | their own two buckets, in the region |
| Edge's upstream, snapshot and policy | us-east4's Python, plane `gcp/us-east4` |
| Edge backend | the zones' two groups, in the backend that is there |
| Firewall | the same rules: they go by service account and tag, not by region |

They are new resources beside the live ones, with the region in their names.
The live topics and buckets keep their names and addresses in Terraform: an
apply refuses a plan that deletes, and a topic made again would lose its
records.

**Python** takes the front doors from the member table and uses each in turn.
It gets the same ranges, and prefers those of its own region, then those of
the first. Without this, us-central1's Python would cross regions for half of
its calls.

**Settles that Python answers stay in us-central1.** From us-east4 the durable
hand-off was measured several times slower. The retry path
(`/v1/internal/gateway/settle`) and the remainder of the settle route go there
as they do now. Section 5 says what that means when us-central1 is lost.

## 5. When things fail

| What is lost | What happens | What is held until it is back |
|---|---|---|
| One node | as today: its workspaces move to the other owners of the region | its leases, until the auditor closes them |
| Every node of a region | after 3 s without a heartbeat the region has no live owner; its workspaces' home is the next region, which grants new leases | below |
| The region's Pub/Sub | its owners cannot confirm a settle; terminals go to the drain log | the same |
| The region whole | both of the above; the load balancer takes the nodes out after some 13 s | the same |
| The link between two regions | each region goes on with the workspaces whose home it is; an authorize whose owner is on the other side goes to Python, a terminal to the drain log, and a stream with its owner there stops | nothing: both logs are read |
| Spanner | as today: no new leases; admission goes on under the leases in hand until their windows end | as today |

**What is held.** A lost region's leases can be closed only from its settle
log, and that is in the region. Until it is back, their money stays reserved.
An owner asks for about a minute of a workspace's spending at a time, ten
dollars at most in one lease, so this is a customer's last minutes and its open
requests, not its balance. The money is the customer's and is released or
charged when the region returns.

- **Open requests** of the lost owners finish. A stream whose heartbeat finds
  no owner is stopped, as when one node dies, and is charged for what it used.
- **Their charges are safe at once and booked late.** They wait in the drain
  log until the lease's auditor is back, so the customer's usage for those
  minutes is complete only then.
- **Nobody closes such a lease early.** A lease closed without its log would
  release money that was spent. If a region's log were gone for good, the
  archive and the refill command (the design, 4.8) are the way, by hand.
- A workspace that is near its allowance may be refused a new lease in the
  other region while the old ones count. Its requests then go to Python, which
  is slower and correct.
- A customer whose balance is nearly all in the lost leases gets 503 and not
  402, by the rule for money that leases hold.

**When only the nodes are gone**, the log is there and wants a reader. The way
is new nodes in another zone of the region, not a reader from outside: a second
kind of auditor would be one more thing to get wrong, for a case that minutes
of Terraform end.

**When us-central1 is lost whole**, a settle for a workspace on the fast path
is answered by us-east4's nodes. One that the nodes pass on goes to us-east4's
Python. A retry around the nodes goes to us-central1 and fails, so a gateway
has one good attempt in place of three. The operator can point that backend at
us-east4 by its one group in Terraform. It is not automatic, because a
serverless backend has no health check to go by, and a backend with both
groups would send us-east4's settles to the slower hand-off every day.

**When a region comes back**, its owners are live again and are the homes at
once. They hold none of their old leases, and ask for new ones. What the other
region granted meanwhile drains as an idle lease does. A region that comes and
goes costs a few leases each time, bounded by the allowance.

### What a front door may conclude from a call that fails

Today a front door that cannot reach an owner for 15 s takes away the lease's
renewal, and one that cannot reach two owners which a peer does reach leaves
the ring. Both are right within a region. Between regions they are not: when
the link fails, every front door on one side would revoke the leases of healthy
owners on the other, one a second.

- **A call to an owner in another region is no evidence**, neither for revoking
  nor for withdrawing. An owner that is dead stops renewing by itself, and the
  front doors of its own region see one that is alive and unreachable.
- A terminal whose owner is in another region is tried through a peer in the
  owner's region first, then through one in its own.

## 6. What must be shown

**The same as today with one region.** Over random members, states and keys,
`Owner` with one region, and with a second at share 0, answers as the function
it replaces. The old function stays in the test for this.

**The rules, each with a test that fails without it:** a home without a live
owner moves to the next region and back; all shards of a workspace share a
home; the shares of Go and Python agree on one set of cases in a file both
read, as the other shares do; a failed call to another region revokes nothing
and withdraws nobody; an address in no range stops the start.

**Money across a loss**, on the emulators, with two fleets on one database and
a settle log each, on a clock the test holds:

1. Requests in both regions, then every node of the first gone and its log
   unread. Every terminal after that is answered or refused, never lost.
2. While it is gone: the sum of what the workspace holds and has spent never
   passes its allowance or its balance.
3. The first region returns. At the end every authorization has one outcome,
   the charges are those of a run in which nothing failed, and nothing stays
   reserved.
4. The same with the link cut and both regions alive, and with the region gone
   in the middle of a hand-off.

**No new model.** `LeaseLifecycle` treats a second owner as the holder of a
lease of its own, and says so. Nothing here changes how a lease is granted,
drained, audited or closed.

**In production** the second region proves itself by its share: it admits,
settles and closes leases of real workspaces every day, and the comparisons
that watch the first region read both. Stopping a region's nodes on purpose is
the operator's to start, never scheduled, and only for the region with the
small share.

## 7. The steps

| Step | What | Before it | The way back |
|---|---|---|---|
| 1 | The code in Go: regions, homes, the rule on evidence. One region is configured, so nothing changes | section 6's tests; a full review, since the nodes run it | the release before |
| 2 | Python prefers its region's front doors. With one region, nothing changes | the shared cases | the setting empty |
| 3 | Every node runs step 1's release, with both ranges and share 0 | 1 | the flags off |
| 4 | us-east4's NAT gateway, topics, subscriptions, archives and alerts | 3 | they cost next to nothing unused |
| 5 | Two nodes in us-east4, outside the balancer. They own nothing while us-central1 has an owner | **every** node past step 3: one that knows no regions would send them half of the workspaces | the nodes leave as any node does |
| 6 | Their groups join the edge's backend. Requests from gateways near them enter there and cross to their owner | an hour of step 5 with nothing paged | the groups leave |
| 7 | Share 1 | a day of step 6; the hourly comparison reads both regions' nodes | share 0; its leases drain |
| 8 | Share 10, and stay | a week of step 7 with every comparison met | as 7 |

A share is a flag of the unit, so a change goes node by node, as any flag does.
In between, the workspaces it moves have an owner in each region.

Every node of a region must be able to carry all of that region's share, and
us-east4's two must carry everything, since that is what they are for. Whether
they do is measured in a load run before step 7, not assumed.

## 8. Watching it

- For each region: live owners, its auditor's oldest unread record, draining
  leases that no tick closes, and its archives' oldest undelivered message. The
  policies that exist name us-central1's subscriptions; each gets its twin.
- **Homes by region**, from the owners' counts of workspaces. A share that is
  set and serves nothing is a fault, and pages after an hour.
- Requests that crossed regions, and their time to the owner.
- Workspaces admitted outside their home. It is 0 on a quiet day, and is the
  first sign that members see each other differently.

## 9. Later, and not decided here

- **Homes by where a customer's requests come from.** A European customer's
  authorizes would be answered in Europe, which is the one gain in speed that
  regions can give. It needs a home for each workspace that moves rarely, a
  region with nodes there, and grants from far away from the database's leader.
- **More than one region of owners for one hot workspace.** Decision 10 says
  no. One region's nodes have to be its limit first.
- **AWS and Azure** stay on Python (decision 6). Their gateways already reach
  the nearest region through the same balancer.
