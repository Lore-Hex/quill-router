# Several owners for one busy workspace

Status: a design note. Nothing of it is built, and nothing needs to be yet. The
design is `fast-admission-and-batched-settlement.md`, 4.3, which splits a hot
workspace into K shards, each with its own owner and leases, and leaves open where K
is kept.

## 1. What limits one workspace today

Every request of a workspace goes to one owner. The nodes have one flag for the
number of shards of all workspaces (`-shards`), and production leaves it at 1. More
nodes do not raise what one workspace can send.

Where that limit lies has not been measured. In run 20 one workspace was offered
1,000 requests a second and about 995 were admitted. The busiest minute of the
busiest node, which was a front door and an auditor too, was at 57% of its processor
(`fast-admission-p1-results.md`).

A second limit may lie at the credit rows. A grant takes its money from the rows in
the order of their numbers, so the leases of a workspace write row 0 as long as it
has money, even when an operator has split the balance over several rows. Whether they
wait for each other there depends on how many auditors book that workspace's leases in
the same moment, and on how long a booking holds the row. Neither has been measured,
so nothing is changed for it. The times of the transactions alone do not show it.
Spanner's lock statistics do: they name the rows that were waited for.

## 2. The proposal

**1. K is one number that an operator sets for a workspace**, in the row that turns the
fast path on for it (`tr_fastpath_workspace`). Every front door reads that table every
few seconds already, so it needs no new read, and every way in gets the same number:
the edge, Python, and a load generator that calls a front door directly. A workspace
without a number has one owner. It is a new column, so it is asked for when it is
wanted. A load run in its own project sets it for all with `-shards`.

The number of the workspace's credit rows was considered and dropped. Quiet workspaces
have sixteen rows from an older scheme, and Python and the edge would each have to
send it.

**2. The owners are different nodes.** Today each shard finds its owner by itself, so
two shards on two nodes share a node half the time. Instead the nodes are put in one
order for the workspace, the one that finds shard 0's owner today, and shard k takes
the k-th. Shard 0 stays where it is. When a node goes, the shards after it move up by
one, and when one comes they can move down. K is at most the number of owners in the
view, so with fewer nodes there are fewer shards.

**3. An owner that a shard has left closes its leases of that shard.** Today they stay
open until they have been idle for ten minutes, and nobody is sent to them. Their room
is money that the workspace cannot use meanwhile, and near its last dollars that
refuses requests which the whole balance would pay for. That can happen with one owner
too, when a node joins. More shards make it likelier, since more of them move. Closing
gives back what no open request holds, at the next checkpoint. The same rule serves
when an operator lowers K.

**4. What a sharded workspace is told when no owner has room is left open**, until step
1 below shows how often a front door answers that it found none. It counts more than the
cases meant here: the front door asks two shards, while a third may have room, and it
answers the same when an owner is out of reach. Today the request then goes to Python,
which asks a front door again and holds the money in the credit rows if that fails. That
is right about the money and slow: at the rate that made the workspace sharded, it is
the storm at one row that the shards are there to prevent. 4.4 says 503 with
`Retry-After` instead. A rule that does so has to hold these:

- A repeat of a request that was admitted finds its admission, and a repeat with another
  body gets its 409. Both come from the path in Python that also makes the hold, so the
  503 is only for a new hold.
- A workspace that can pay is not refused for good. With three dollars left and no
  lease, a request of 60 cents makes an owner ask for $1.20, which would leave less than
  the two dollars that a grant has to leave. Every repeat ends the same way, and only
  the synchronous path can admit it.
- The same when the money lies in leases of several owners, each with too little room
  for the request. Today an owner writes such a case to its log. Closing its small leases
  for it is built and switched off, and it counts the leases of its own shard alone, so
  each of two owners can find that closing them would not help.
- A request that needs more than the largest lease, ten dollars, takes the synchronous
  path, sharded or not. No owner can hold it.
- A process of Python whose copy of the switch is empty or old does not know the number.
  That is not the same as one owner.

A heartbeat, a settle and a refund need no change. They go to the owner and the lease
in their envelope.

## 3. What does not change

- **The money.** Every lease is money set aside by itself, and every grant reads all of
  the workspace's credit rows and the sum of its leases in its own transaction. Several
  owners cannot grant more than one could.
- **What stands reserved** does. A lease is sized by its own shard's charges of the last
  minute, its holds, and twice what it could not serve, up to ten dollars. One large
  request that two shards refuse can start two leases of ten dollars, and one of them
  stays idle for ten minutes.
- **A key's own limits** do not rest on the owner. The edge and Python check them, as
  they do with one owner.
- **Debt.** A workspace that is marked in debt gets no new lease, by the grant's own
  read, and the edge stops within its cache's 15 seconds. Python does not look at the
  mark for a request that a lease admits, so the leases that exist can be used on. The
  enabler, every quarter of an hour, turns the workspace off, and its owners stop within
  seconds of that. If the enabler is paused or fails, a lease in use lasts up to its
  hour. In that time requests can come to more than the lease holds, each by what it
  runs over its estimate. The design wants owners to stop within the cache's age (4.7).
  This is a gap today, with one owner, and it is mended by itself and not here.

## 4. The steps, when they are wanted

| Step | What | How it is seen to work |
|---|---|---|
| 1 | A load run with one workspace at 4,000 a second, `-shards 4`, and four owners | A made-up workspace is chosen whose four shards fall on four nodes already, so nothing is built for it. Each of the four admits a fair part; and what the credit rows cost |
| 2 | The owners of a workspace's shards are different nodes, and an owner closes the leases of a shard that has left it | A test over many made-up fleets: K shards on K nodes, shard 0 as before, and which shards move when a node goes or comes. And one where the room of the left lease is free again after a checkpoint |
| 3 | What is told when no owner has room, by a design of its own that takes the list in section 2 and step 1's numbers | A test for each point of the list |
| 4 | The column, and the number in the switch's copy, on the nodes and in Python | Asked for by itself |

Step 1 belongs to the load runs. The others wait until one workspace comes near 500
requests a second, and step 3 comes before the column of step 4 sets any workspace's
number above one. If step 1 shows waiting at credit row 0, the grant can start at another
row for each lease. That has its own work: the donors stay in ascending order in what is
written, the model that tests the money has to follow, and Python's rebalancing of the
rows must not undo it.
