# Several owners for one busy workspace

Status: a design note. Nothing of it is built. The design is
`fast-admission-and-batched-settlement.md`, 4.3, which says that a hot workspace is
split into K shards and leaves open where K is kept.

## 1. What limits one workspace today

Every request of a workspace goes to one owner. The nodes have one flag for the
number of shards of all workspaces (`-shards`), and production leaves it at 1.

- **The owner's node.** In run 20 one workspace sent 1,000 requests a second, and
  the node that owned it was at 57% of its processor
  (`fast-admission-p1-results.md`). That node was also a front door and an auditor.
  So one owner carries more than 1,000 a second and probably less than 2,000. More
  nodes do not raise it.
- **The credit row.** A grant takes its money from the workspace's credit rows in the
  order of their numbers, from row 0 on, and a booking writes the rows that its
  lease took from. So the leases of a workspace all write row 0 as long as it has
  money, even when an operator has split the balance over eight rows. The leases of one
  auditor are booked in one transaction. Those of several are not, and they wait for
  each other at that row. Today there are two auditors. With forty, and a round of
  bookings in each every second, one row would be written forty times a second, and
  a write holds it for some 25 ms.

The second limit is there with one owner too, since a busy owner has many leases and
Pub/Sub deals them out among the auditors.

## 2. The proposal

**The number of owners is the number of credit rows, but at most the number of
owners there are, and one while the balance is small.** An operator splits a busy
workspace's balance over several rows already, up to 64, while it runs. That is the
statement that the workspace is busy, so nothing new is stored and no column is
added.

1. **Who knows it.** The edge reads the credit rows before it admits, and keeps what
   they say for a moment (`CreditState.Shards`). It sends the number along with the
   authorize. A front door that gets none, as from Python, takes 1.
2. **At most the number of owners in the front door's view.** Two shards on one node
   help nobody, and each lease costs its auditor a write every few seconds.
3. **One while the headroom outside leases is under 20 dollars for each shard**, twice
   the largest lease. `CreditState` gets the headroom for this. It is a rule of
   thumb and protects no money: section 3 says what does.
4. **Shards land on different nodes.** Today each shard's owner is found by itself, so
   two shards on two nodes share a node half the time. Instead shard 0 keeps the
   owner that it has, and each next shard takes the best of the nodes that no shard
   before it took. A node that goes moves its own shard, and at most those that had
   been pushed aside by it.
5. **A grant starts at the credit row that the lease's number picks** and goes on from
   there, round to the first. This spreads the bookings over the rows for one owner
   as well, so it comes first and by itself. A grant still reads every row, to weigh
   the whole balance, and so waits for bookings on all of them. That is off a
   request's path, and an owner asks at most once a second for each shard.

A heartbeat, a settle and a refund need no change: they go to the owner and lease in
their envelope.

## 3. What can go wrong

- **Two front doors see different numbers for a while**, after a split or when a node
  joins. A request then goes to a shard that another front door would not pick.
  Every lease is money set aside by itself, so either owner may admit it. What it
  costs is a lease that nobody uses, which closes after ten minutes.
- **A small balance is spread over several leases.** A lease is sized by its own
  shard's charges of the last minute, from one cent to ten dollars. So K owners
  together hold about what one would, and at most one more cent each at rest. But
  the room left in one lease does not help a request at another. A front door asks
  a second shard before it gives up, and Python after it, which can only use money
  outside leases. This is the refusal that a workspace near its last dollars can
  meet today with one owner, and rule 3 keeps it from getting likelier.
- **The headroom swings around the limit of rule 3**, and the number of owners with
  it. Each swing leaves idle leases for ten minutes. If the log shows that it
  happens, the way back up gets a higher limit than the way down.
- **A key's own limits** do not rest on the owner. The edge checks them against the
  key's rows and what its own process has admitted lately, and that stays.
- **The switch, the pause and the debt mark** are read by every grant in its own
  transaction. More owners change nothing in it.

## 4. The steps

| Step | What | How it is seen to work |
|---|---|---|
| 1 | A grant starts at the row that the lease's number picks | A test: 64 leases of a workspace with eight full rows take from all eight. In production the lock waits at the credit rows |
| 2 | Owners on different nodes (rule 4), with K still 1 | A test over many made-up fleets: K shards on K nodes, shard 0 as before, and how many shards move when a node goes |
| 3 | Owners and front doors take the number, and the edge sends it (rules 1 to 3) | The nodes take the field one release before the edge sends it, since an older one refuses a field that it does not know |
| 4 | A load run with one workspace at 4,000 a second and four owners | The plan of `fast-admission-load-20000.md`, section 7, asks for it by itself |

Step 1 is worth doing now: it is small, and split balances exist already. The others
wait until one workspace comes near 500 requests a second, or until step 4 is
wanted.
