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
so nothing is changed for it. The load plan's measurements by kind of transaction
show it.

## 2. The proposal

**1. K is one number that an operator sets for a workspace**, in the row that turns the
fast path on for it (`tr_fastpath_workspace`). Every front door reads that table every
few seconds already, so it needs no new read, and every way in gets the same number:
the edge, Python, and a load generator that calls a front door directly. A workspace
without a number has one owner. It is a new column, so it is asked for when it is
wanted. A load run in its own project can set it for all with `-shards`.

The number of the workspace's credit rows was considered and dropped. Quiet workspaces
have sixteen rows from an older scheme, and Python and the edge would each have to
send it.

**2. The owners are different nodes.** Today each shard finds its owner by itself, so
two shards on two nodes share a node half the time. Instead the nodes are put in one
order for the workspace, the one that finds shard 0's owner today, and shard k takes
the k-th. Shard 0 stays where it is. When a node goes, the shards after it move up by
one, and each that moves starts a lease at its new owner. K is at most the number of
owners in the view, so with fewer nodes there are fewer shards.

**3. When two owners have no room, the answer is 503 with `Retry-After`.** 4.4 says so
already, and that a sharded workspace never takes the synchronous path. The front door
does ask a second shard. But its answer is the one of an unsharded workspace, so the
edge passes the request to Python, which asks a front door again and then holds the
money in the credit rows. At the rate that made the workspace sharded, that is the
storm at one row that the shards are there to prevent. So the front door's answer says
that the workspace is sharded, and Python ends the request there.

**4. K falls only when an operator lowers it**, or when there are fewer owners. The room
of a shard that is no longer asked stays reserved until its lease is ten minutes idle
and closes. For a workspace near its last dollars that can refuse what the whole
balance would pay for. So K is lowered while the balance is well above what the leases
hold, ten dollars each at most, and the enabler reports a sharded workspace whose
balance is under twenty dollars for each shard, so that somebody lowers it in time.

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
  read. The enabler turns it off at its next run, within about a quarter of an hour,
  and the leases that it has close. Until then they can be used up through Python, at
  most to what they hold. That is money set aside before the debt, and it is so with
  one owner. The design says that owners stop within the cache's age (4.7), which is
  true of the edge alone.

## 4. The steps, when they are wanted

| Step | What | How it is seen to work |
|---|---|---|
| 1 | The owners of a workspace's shards are different nodes | A test over many made-up fleets: K shards on K nodes, shard 0 as before, and which shards move when a node goes |
| 2 | A sharded workspace without room is answered 503, by the edge and by Python | The tests of both, and that neither writes a hold |
| 3 | A load run with one workspace at 4,000 a second, `-shards 4`, and four owners | Each of the four admits a fair part; and what the credit rows cost |
| 4 | The column, and the number in the switch's copy | Asked for by itself |

They wait until one workspace comes near 500 requests a second, or until step 3 is
wanted. If step 3 shows waiting at credit row 0, the grant can start at another row for
each lease. That has its own work: the donors stay in ascending order in what is
written, the model that tests the money has to follow, and Python's rebalancing of the
rows must not undo it.
