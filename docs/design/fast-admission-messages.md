# Fast admission step 15: `/v1/messages`

Status, 2026-12-29: designed, and being built switched off. This replaces the design
of 2026-12-23 (#3851), which had six settings, heartbeats on these streams and a
gateway that meters them. Step 17 (`fast-admission-not-streaming.md`), designed after
it, freezes a request's prices without heartbeats, and that is all this route needs.

It uses the words of `fast-admission-terminals.md`: a leased row is *marked* when the
auditor writes its settle's records, and the edge *answers* a settle when it settles it
without Python.

## 1. What keeps the route on Python

| Request | What it misses | Why |
|---|---|---|
| streams | the lease: Python reserves on the credit row and settles it | a stream is leased only when Stage D lets it in, which takes chat and responses alone, since the gateway sends no heartbeat for a messages stream |
| does not stream | the mark: Python writes its records | only a request with its prices frozen on the row is marked, and step 17 freezes chat's and responses' |
| both | the ticket: the settle comes on the older wire, which the edge passes to Python | `authorize_additions` gives none for the route, and the gateway asks for none |

## 2. The rule

**A `/v1/messages` request is one that sends no heartbeats, whether it streams or not,
and is admitted as step 17 admits one that does not stream.**

What a lease is told with `Stream` is whether heartbeats will come. They set the point
up to which a hold is charged when no settle comes, and the owner ends a hold that
stops sending them. Without them a hold lasts to its end of life and ends uncharged,
which is what an unsettled messages stream does today. So such a stream is admitted
with `Stream` false and no `Ceiling`. Its settle still says that it streamed, and that
is where the records, the ticket's claim and the customer's pages take it from.

**Who is let in.** Step 17's rule with another route: leased; route `messages`; every
candidate paid with credits at standard prices; no candidate with an estimated count of
tokens; no receipt fee, markup, extra cost (Claude's own web search has one), partner or
batch price; no `service_tier`; an accepted boot. Whether it streams is not asked, and
neither are Stage D's own settings.

**The row.** It gets `pricing_snapshot`, `heartbeat_seq` 0 as every row with frozen
prices has, and a reason of its own in `stage_d_reason`: `leased_messages`. The mark is
`settle`, never the second one.

**The answer to authorize** stays as it is but for the ticket. `stage_d` is not eligible,
for the reason it says today, `route` for a stream. The new reason is the row's alone.
`candidate_cost_reporting` is false, and there are no `candidate_prices` or `cap_micro`.

**A ticket** is given to a request whose row has the new reason, and to no other of the
route: an unmarked settle with a ticket costs Python more commits than one on the older
wire. So the ticket needs no setting of its own. It is given as chat's is: a node that
leases the request asks Python to sign one, and a request that Python leases itself (one
that names the model by Anthropic's own id, say, which a node passes on) is answered with
its frozen prices and no ticket, but for the operator's overlap list
(`async_settle_admits_request`). Its row is marked all the same, and its settle comes on
the older wire, where Python asks the lease. Where the workspace has no share of
step 15, a node that asks Python to sign one for this route is answered
`async_eligible` false (`messages_off`), as for a decide with its setting off, where the
body was refused with a 422 before.

**A heartbeat** for such a row is refused, `out_of_cohort`, as for step 17's.

**The gateway** changes in one thing: it asks for a ticket on this route too
(`X-TR-Settlement-Mode`), and settles with it where it has one. A gateway that does not
ask gets none, so the header says what a declaration at the boot would. How it relays a
stream, when it settles and what it tells the client do not change. It settles on the
older wire what it does for chat: estimated usage, one-hour cache writes, a price tier
that the provider told it, another cache convention than the candidate's. Python asks
the lease for those, and the auditor writes their records all the same.

## 3. What a customer can notice

What step 17's can. The cost is in the answer as before. The generation, the activity
and the key's usage show seconds later, when the auditor has written them.

A reply that does not stream names the model, the provider and the usage type that the
answer to its settle gave. The answer to a settle with a ticket has none of them, so
the gateway takes them from the route it selected, before it is ever given a ticket.

A messages stream is still not cut at its estimate, since nothing meters it, and a
charge above the hold is taken whole, as today.

## 4. Settings

Both off at first, and then no byte changes on a row, in an answer or in the policy.

| Setting | What it does |
|---|---|
| `TR_FASTPATH_MESSAGES_PERCENT` | the workspaces, by their share at step 15, whose messages requests are leased whether they stream or not, freeze their prices, get a ticket where the gateway asks, and are marked, all but a hundredth |
| `TR_FASTPATH_EDGE_SETTLE_MESSAGES` | the edge answers their settles; without it the edge prices each one with a ticket beside Python and compares |

A percent above 0 needs `TR_FASTPATH_SETTLE_MARK_PERCENT` at 100, as step 17's does, and
the second needs `TR_FASTPATH_EDGE_SETTLE_PERCENT` at 100. A messages request that does
not stream is leased with the percent at 0 too, as today.

## 5. Order

1. One change of the router and the nodes, readers and writers together: both settings
   stay off until every router, the settle drain and every node run it, and nothing in
   it writes such a row before.
2. The gateway asks for tickets. On its own this changes one member of an answer:
   `async_eligible` is `false` where it was absent. It may go out before 1.
3. The percent: a tenth, then all, with step 17's sizes between them or in the tenth's
   place when it has too few. The edge compares every settle that has a ticket.
4. The edge answers.

It is counted apart from step 17, so neither waits for the other. A difference names
its authorization, and so its route.

## 6. What each size is read by

Step 17's gates (its section 6) with this step's number:

- the hundredth is by step 15's number, and Python counts it as `step=15`;
- the edge adds `messages={...}` to its line of totals, streams or not, and such a
  settle is not in `not_streaming={...}`. In both, an end that is of the edge's
  hundredth too is counted once more, as `held_back.<word>`: the two steps' answers
  are two settings, and what the edge compares of the one, since it does not answer
  them yet, says nothing of the other's size;
- `close_off.py held-back` and `comparison_day.py --of settle --size` take `--messages`
  as they take `--not-streaming`, with the same numbers to reach.

A page, a difference or a quarantined settle stops a size as it does today.

The comparison of the routing (`fastpath edge shadow:`) knows both of Python's answers.
A messages request that got no lease is answered `async_eligible` false alone, with no
ticket and no snapshot, so the edge compares that one with its own decision without a
lease, and it is a difference where the row that is read back has a lease after all.

## 7. The way back

Each setting back to what it was, and a deploy. Requests that are under way keep their
marks. **Once a percent has been above 0, neither the routers nor the nodes go back
below the change of section 5, item 1**: an older release can not read such a row.

## 8. Tests

- The shared cases of authorize, the policy, the marked rows, the settles and the full
  records get a messages request that streams and one that does not, with the settings
  on, in Python and in Go. With them off, today's files stay as they are, byte for byte.
- A messages stream with the percent at 0 is not leased. With it on, the lease is told
  `Stream` false and no `Ceiling`.
- The settle of such a stream records that it streamed, on the older wire and with a
  ticket, from Python, the edge and the auditor alike.
- It never gets the second mark, a heartbeat is refused, and a hold that is never
  settled ends uncharged on each way that ends one.
- Claude's own web search, a receipt, a markup and a service tier stay out.

## 9. Left for later

Heartbeats on these streams would let a stream be charged up to its last heartbeat when
a gateway stops, and be cut at its estimate. Neither is needed to take the route off
Python. A gateway can already declare that it sends them (#3895); no gateway does, and
nothing here reads it. The design of 2026-12-23 has what that would take.
