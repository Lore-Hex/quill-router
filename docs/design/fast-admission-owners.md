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
Spanner's lock statistics do, which name the rows that were waited for, together with
how many leases of one workspace a booking takes from the same row.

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

**4. When two owners have no room, the answer is 503 with `Retry-After`.** 4.4 says so
already, and that a sharded workspace never takes the synchronous path. The front door
does ask a second shard. But then the edge passes the request to Python, which asks a
front door again and holds the money in the credit rows if that fails. At the rate that
made the workspace sharded, that is the storm at one row that the shards are there to
prevent.

- Python goes by the number in the switch's row, which it reads already, and not by the
  front door's answer. An answer can be missing, and with fewer nodes the number of
  shards in use can be one.
- A request that needs more than the largest lease, ten dollars, cannot be held by any
  owner, however often it is tried. It takes the synchronous path, sharded or not, and
  is not sent to a front door. There are few of those.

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
| 3 | A sharded workspace without room is answered 503, by the edge and by Python, with and without an answer from a front door | The tests of both, and that neither writes a hold. One for a request over ten dollars |
| 4 | The column, and the number in the switch's copy, on the nodes and in Python | Asked for by itself |

Step 1 belongs to the load runs. The others wait until one workspace comes near 500
requests a second. If step 1 shows waiting at credit row 0, the grant can start at another row for
each lease. That has its own work: the donors stay in ascending order in what is
written, the model that tests the money has to follow, and Python's rebalancing of the
rows must not undo it.
