# The load test of the fast path at 20,000 generations a second

Status: a plan. Nothing of it is built, and it starts only once its cost is
agreed. 20,000 a second is about the rate that one quadrillion tokens a month
needs on average. The design is `fast-admission-and-batched-settlement.md`, and
what was measured until now is in `fast-admission-p1-results.md`.

## 1. What it answers

The largest run so far (run 20) held 1,000 a second for five minutes: one
workspace, one owner, and one Spanner node whose processor was about 18% busy.
From that, ten nodes should carry 21,000 to 28,000 a second. Three things in
that sentence were never measured:

1. **Do the database's writes spread over its nodes?** Every row of a lease is
   beside the others of its workspace, so one workspace says nothing of this.
2. **Does the fleet's rate grow with its nodes?** Each node is a front door, an
   owner, an auditor and a stager at once, and every front door talks to every
   owner.
3. **Does the log keep up?** Its limit is one megabyte a second for a lease,
   and for the fleet the quota of the project.

A fourth is a gap in the code and needs no run to be seen. **One workspace has
one owner today.** The design splits a busy workspace over several and records
their number with it (4.3). In the code the number is one flag for all
workspaces, and production leaves it at one. So the busiest customer is held to
what one node and one lease carry, a little above 1,000 a second. Section 6 has
it.

## 2. Where it runs

**In a project of its own, with a database, topics and nodes of its own, and
nothing shared with production.** At this rate the test fills ten Spanner nodes
to the point where production's would have to grow, and production's stay as
they are. Customers' requests share those ten. A test that is meant to find a
limit cannot run beside them.

- The database is a `nam6` instance of the same edition, with
  `fastpath/schema/fastpath.sql`. Its size is fixed for each run. An autoscaler
  that moves in the middle would hide what is measured.
- The nodes are what production runs: the same release, machine type, start
  script and settings. Only the names differ.
- No Python, no gateway and no provider takes part. The generator speaks to the
  front doors as it did in the runs before. What the edge and the balancer add
  was measured on real traffic.
- The project is deleted at the end, and with it everything that costs.

## 3. The runs

Each rung is a warm-up of ten minutes that is not counted, then the time in the
table. A new database has all its rows in one place, and spreads them only under
load, so numbers from a cold one mean nothing.

| Rung | Rate | Workspaces | Spanner nodes | Go nodes | Time |
|---|---|---|---|---|---|
| 0 | 1,000 | 1 | 1 | 2 | 5 min |
| 1 | 5,000 | 500 | 3 | 8 | 10 min |
| 2 | 10,000 | 1,000 | 5 | 15 | 10 min |
| 3 | 20,000 | 2,000 | 10 | 30 | 30 min |
| 4 | 20,000 | 2,000 | 10 | 30, then a zone's 10 are stopped | 20 min |

- **Rung 0 is run 20 again.** If it differs from run 20 by more than runs 19 and
  20 differ from each other, the copy is not like production, and nothing else
  is run until that is understood.
- **Rung 1 decides whether to go on.** It shows for a few dollars whether the
  cost of a write stays what it was at 1,000. If it does not, the fault is
  looked for there, and not at 20,000.
- Half the workspaces of a rung get nine tenths of its load. Even load would
  hide that leases fill up at different times.
- The Go nodes are for 700 a second each. Run 20 had an owner at 57% of its
  processor at 1,000, and one zone of three has to be able to go.

## 4. What counts as passed

- **Money first.** Every workspace's audit has no problem and no fault usage.
  Every admitted authorization is decided once. The charges that the generators
  counted are the charges that the database booked, to the microdollar.
- An admitted authorize takes under 5 ms at the median and under 10 ms for nine
  in ten, measured at the generator (section 3 of the design).
- Busy answers are under one in 200, as in run 20.
- The oldest undelivered record stays under two minutes, and ten minutes after
  the last start nothing is left to do.
- Spanner's high-priority processor time stays under 45% at ten nodes, with no
  minute above 60%.
- At rung 4, the requests of the zone that was stopped are lost or charged as
  the design says, nobody else's is touched, and the rate is back within a
  minute.

A miss is written down with its cause and is not run again until something was
changed.

## 5. What it costs

List prices, for one pass over all rungs, with time to set up and look between
them.

| What | How much | Cost |
|---|---|---|
| Spanner | 1 node for 2 h, 3 for 2 h, 5 for 2 h, 10 for 4 h, at $3.705 | about $215 |
| Spanner while it is being built | a tenth of a node for 5 days | about $45 |
| Go nodes and generators | about 200 machine hours, at $0.13 to $0.27 | about $35 |
| Pub/Sub | about two thirds of a terabyte, delivered and archived | about $85 |
| Traffic between zones, storage, logs | | about $35 |
| **Together** | | **about $420** |

A second pass over rungs 3 and 4 is about $250 more. **The ceiling is $700**,
as a budget alert of the project, and the runs stop there. Rungs 0 and 1 alone
are about $100.

## 6. What has to be written first

1. **The node's names come from its settings.** The start script and the unit
   name production's topics, subscriptions and database. The work for a second
   region (`fast-admission-regions.md`) needs the same change, and one change
   serves both.
2. **A Terraform module for the project**, `infra/fastpath-load/`, with state of
   its own: the database, the topics with their archive, the accounts, and the
   nodes by count.
3. **The generator on several machines.** Each takes a share of the rate and of
   the workspaces, with a seed of its own, and one command joins the reports. It
   also learns to give some workspaces more than others.
4. **The workspaces.** A command that writes a number of funded ones into the
   test's database, and refuses any other database.
5. **The audit of all of them**, and the sum against the generators' own.
6. **A busy workspace on several owners.** Their number becomes a fact of the
   workspace, as the design has it. It needs a note of its own that says where
   the number is kept. The first candidate needs no new column: an operator
   splits a busy workspace's credit over several rows already, for the same
   reason, and the number of those rows can be the number of owners. The note
   has to show what a small balance does when it is split over more leases, and
   that front doors which see different numbers for a while do no harm. A rung 5
   then puts 5,000 a second on one workspace beside 15,000 on the others.

Items 2 to 5 do not touch production. Item 1 changes the script that production's
nodes start with, and must leave what it renders for them as it is.

## 7. In which order

After what makes the core whole: the refill, the stop by age, the settles that
nobody can decide, and the heartbeat route at 100%. The nodes that are tested
are then the nodes that stay. Items 1 to 5 can be written while those roll out.

What it does not test: the balancer, the gateways and Python at this rate, a
second region, and a day of it. The records that one day at 20,000 a second
leaves are a matter of what the database is asked to keep, which is decided when
the load is near.
