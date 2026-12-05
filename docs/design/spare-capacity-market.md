# NYTE Spare: a market for idle confidential capacity

Status: design, plus the first piece of code. `src/trusted_router/spare_market/`
holds the rules as pure functions (the auction, an order's life, prices and
charges) and the schema of the exchange database. Nothing calls them yet: no
route, no service, no table in any deployed database. The sections marked
"planned" describe what is not built. "NYTE Spare" is a working name.

## Why

Providers have confidential capacity that sits idle for part of every day, and
buyers have work that does not need an answer now: evaluations, backfills,
classification, document processing. Today the only way to connect them is the
ordinary price list. This design lets a provider offer idle capacity through
its dashboard at a price tied to the grade index, and lets a buyer post work
with a price limit and a deadline. The buyer names a capability grade, not a
model or a provider, and the work always runs in confidential compute.

Three things already exist and are reused, not replaced:

- **The batch API** (quill-cloud-proxy, `docs/design/batch-api.md`): batches of
  requests, stored encrypted, run by a worker inside the attested gateway. A
  spare order is a batch with one more block.
- **Grades**: the index publishes four capability grades, and the catalog has an
  alias for each (`trustedrouter/frontier`, `advanced`, `professional`,
  `efficient`).
- **Provider accounts and payouts**: the provider portal, earnings balances and
  the payout rail.

What is new is the part that decides who runs where, when, and at what price.

## What trades

| Term | Rule |
| --- | --- |
| Instrument | Work on one capability grade, run in confidential compute. B (Professional) and C (Efficient) first. |
| Deliverable | Any model on the grade's published, dated list. The grade is a floor (quality, context length, output length, features), not a model. An order that needs more than the floor is refused at entry, so every offer in a grade can serve every order in it. |
| Quantity | Requests. One request occupies one slot of a provider's capacity until it finishes. |
| Unit of charge | The weighted token: a cached input token counts 1, an uncached input token 10, an output token 40. |
| Price | Microdollars per billion weighted tokens. Quoted to people as a percentage of the grade index. |
| Order type | Limit only. A bid is good until its deadline, 2 to 48 hours out. |
| Naming | Nobody is named before a fill. The result names the model that ran. |

One number prices everything: at price `p` the input rate is `10p`, the output
rate `40p` and the cached-input rate `p`, with no rounding between them. The
index quotes a blended token under its published mix (80 cached : 17 input :
3 output), which is 3.7 weighted tokens per token, so "100% of index" for a
grade at $133 per billion tokens is a price of 35,945,945: $0.359 per million
input tokens and $1.438 per million output tokens.

The 1 : 10 : 40 shape is a choice, not a measurement (see Decisions).

## Orders and offers

**A bid** is a batch with a price ceiling and a deadline. The ceiling is an
absolute price, and the order is funded at it before it enters the book: the
hold is the sum, over its requests, of the most each could cost at the ceiling
(all input uncached, output at its cap, rounded up). That sum covers any way
the order is later split up and charged, at any price up to the ceiling; a
property test checks it.

A bid may also be pegged to the grade index as a percentage, resolved again at
every round. Its limit in a round is then the lower of the peg and the
ceiling: a falling index lowers the bid, and a rising one cannot take it past
what it funded. A buyer who types "40% of index" gets a ceiling of that
percentage at the index level of the moment.

**An offer** is a provider's limit for one model in one grade plus a ceiling on
concurrent spare requests. Each round the offer's quantity is the ceiling less
what is already running. A provider pauses and resumes its own offer; the
exchange can suspend one.

Bids and offers pegged to the index resolve through the same function, so
equal percentages meet unless the bid's ceiling binds. A price change takes a
new arrival priority, as on any exchange. If the index has not published,
pegged orders sit out; fixed ones still trade, and the round records no index
level.

## A round

Every grade clears on a short fixed interval (60 seconds planned). A round
first expires what is past its deadline, then makes one call to
`clearing.clear(bids, asks)`:

1. Bids whose owner also has an offer in the round sit out. An account never
   trades with itself.
2. Bids are ranked by higher limit, then earlier deadline, then earlier
   arrival. Offers are ranked by lower limit, then other providers before the
   operator's own capacity, then earlier arrival.
3. The best bid is matched to the cheapest offer, and so on down both lists,
   while the bid's limit is at least the offer's.
4. Every fill in the round trades at one price, the lowest that clears the
   round: **the dearest offer that had to be used, or the best bid left
   wanting, whichever is higher.** One exception: when a single buyer took
   everything that traded, that buyer's own unfilled work does not count.

Four rounds, one provider offering 64 slots at 30:

| Book | Fills | Price | Why |
| --- | --- | --- | --- |
| One buyer, limit 50, 10,000 requests | 64 | 30 | Nobody else wanted the capacity. |
| The same, plus a second buyer at 45 | 64 to the first | 45 | Going first cost the second buyer's bid. |
| The first buyer adds another order at 45 instead | 64 | 30 | The only buyer in a round is not bidding against itself. |
| The first buyer, plus a buyer of 4 requests at 70 | 4, then 60 to the first | 50 | The first buyer is left wanting behind someone else, so its bid is the price. |

### One exception to the textbook price

Exchange call auctions pick the price that maximises matched volume, then the
one that leaves the smallest imbalance, then apply tie-breaks that differ by
venue, typically toward the side left unfilled and last toward a reference
price (the Nasdaq and Euronext crosses are two); frequent batch auctions
(Budish, Cramton and Shim) clear where supply meets demand. Leaving aside
venue protections such as price collars, under any of these a bid that is
only partly filled sets the price, because its remainder is unfilled demand
at every lower price.

That is right for a stock traded against a stock. Here capacity is a flow: a
provider frees a few slots a round, while an order holds thousands of
requests. A large order is partly filled in every round it trades, so under
the textbook rule a buyer would pay its own limit for its whole batch even
when nobody else wanted the capacity. The rule above is the textbook's lowest
clearing price with that one case taken out: the unfilled work of a round's
only buyer does not count as a bid left wanting.

The exception is narrow on purpose. If no served buyer's remainder counted,
priority would be free: a buyer could bid high, take most of a round, leave
one slot to the buyer behind it, and pay only the provider's price. As it is,
anyone served while another buyer is left wanting pays at least that buyer's
bid.

Properties that follow, each checked by a property test against a definition
written independently of the engine:

- Volume is the most that can trade at any single price.
- The price is inside the limit of every filled bid and every used offer.
- The price is the textbook's lowest clearing price (with N requests in the
  book, the N-th smallest of all limits): of the book as it stands when two
  or more buyers are served, and of the book with the lone buyer's orders cut
  down to what they received when one is.
- No cheaper offer is left idle, and nobody is served ahead of another
  buyer's better bid without paying at least that bid.
- At the price, the volume is all the willing demand or all the willing
  supply, whichever is smaller.
- With requests of one size, bidding above your value never pays, to within
  the rounding of charges (half a microdollar per grant; see below).
- Splitting an order into pieces that keep its place in the queue changes
  neither the price nor the fill.
- Raising the limit of an order that is already filled in full changes
  neither the price nor how much any order or offer trades. It can change
  which provider serves the order.
- The result does not depend on the order the book is read in: whatever is
  still tied after price, deadline and arrival goes by id.

What the rule does not remove, each pinned by a test:

- **Bidding low or asking for less can pay**, as in any uniform-price
  auction. With 100 slots offered at 30, a buyer bidding 50 for 100 requests
  against another bidding 45 for one request pays 45; asking for 99 requests
  instead, it pays 30.
- **Pooled orders are one buyer.** The exception follows the account. In the
  fourth round above, the same two orders placed by one account clear at 30,
  not 50. A reseller gets that by construction; unrelated buyers could share
  an account to get it.
- **A buyer can reorder its own work by what it bids.** A round counts
  requests and a charge counts tokens, so a buyer alone in a round can put
  its own larger request into the free slot by bidding more for it. That
  takes nothing from another buyer: getting ahead of someone else still costs
  their bid.
- **Rounding.** A charge is rounded to the microdollar once per grant, so
  work served in k grants is charged within k/2 microdollars of its exact
  cost. How a round happens to split an order across providers can
  therefore move what it pays: two ways of splitting the same work, into k
  grants and into m, can differ by up to (k + m)/2. Two one-token requests
  that cost exactly 3 microdollars are charged 2 + 2 when two providers
  serve them and 3 when one does. Six that cost exactly 7.5 are charged 7
  when three grants carry one, one and four of them, and 9 when each
  carries two.

A known weakness: a seller with a second account could lift the price a lone
buyer pays, by bidding just under it or by buying a little ahead of it each
round. Such bids must be funded and can fill. It is a surveillance item,
listed under Integrity.

### Departures from exchange convention

| Convention | Here | Reason |
| --- | --- | --- |
| Thin markets uncross a few times a day, or only when a buy can meet a sell. | A fixed 60-second round that trades only when a bid meets an offer. | Idle capacity cannot be stored. The closer analogue is real-time power dispatch, which grid operators run again every five minutes. |
| Ties at a price go by time, or pro rata. | Earlier deadline first, then time. | At equal price the more urgent work goes first. Earliest-deadline-first is the usual discipline for deferrable loads (Bitar and Xu, arXiv:1407.1601, pair it with prices set per deadline; here the buyer sets the price, so that result does not carry over). It does not always finish the most orders: a large urgent order can hold back a small one. |
| The best unfilled bid sets the price. | The same, except that the unfilled work of a round's only buyer does not count. | Above. |
| Self-match prevention is mostly specified for continuous trading; some venues also apply it at auction order entry. | Written for the auction: the bid sits out, the offer stays. | A provider buying its own capacity would print volume and a price with no transfer behind them. |
| An operator that also trades is treated as any member. | The operator's capacity is marked, used last at its price, and its share of each round's volume is published. | Benchmark principles ask that a published price be anchored in arm's-length transactions (IOSCO, Principles for Financial Benchmarks, principle 7). The operator selling into its own market is one conflict a reader should be able to see. Trades between related accounts are a separate matter, for surveillance. |
| Index-linked trades are kept out of the index they reference. | Spare prices are a separate published series and never an input to the grade index. | Pegged orders reference the index; an index fed by them would chase itself. |

## An order's life

Statuses carry the names an exchange uses (FIX `OrdStatus`):
`pending_new`, `new`, `partially_filled`, `filled`, `canceled`, `expired`,
`rejected`. One thing differs from a securities exchange: a fill is a promise
of work, not a finished trade. So every unit of an order is in exactly one of
four places:

- **open**: in the book, waiting for capacity at its price;
- **granted**: matched to a provider and not yet delivered or handed back;
- **done**: delivered and charged;
- closed: removed without being delivered.

```
received ──funded──▶ new ──fill──▶ partially_filled ──fill──▶ filled
    │                 ▲                    │    ▲                │
 rejected             └──── handed back ───┘    └─ handed back ──┘
                 cancel / deadline from any working status ──▶ canceled / expired
```

- An order enters the book only when its hold has landed.
- Work a provider fails to deliver goes back to open at no cost, so `filled`
  can step back to `partially_filled`.
- Cancel is free and immediate for open work. Work already granted is not
  reopened: what is delivered is charged and what comes back is closed. The
  cancel is meant to withdraw the grants no gateway has claimed yet, so
  that only requests already running finish (planned, with the service).
- At the deadline, open work is dropped, or (the buyer's choice at entry) run
  in the ordinary batch lane at the ordinary price.
- After cancel or expiry nothing reopens.
- The hold is released once, in one instruction, when the order is final:
  rejected, or completed, canceled or expired with none of its work still
  granted. Granted work is matched to a provider and not yet delivered or
  handed back, whether or not a gateway has started it. An order that still
  has open work keeps its whole hold however much has been delivered,
  because the next round can fill the rest. After a cancel or a deadline
  the release waits for the granted work, and until then the unused part
  stays held. An order rejected, or canceled before its hold landed, has
  nothing to release.

`lifecycle.OrderState` is this model. It can be built only in a state its
steps can reach, and the database's CHECK constraints accept exactly the
same states: tests try every combination of status and quantities, up to
eight units against the constructor and up to three against PostgreSQL,
and compare what each accepts with the reachable set.

## Money

All arithmetic is in integers.

- **Charge** for a grant: weighted tokens times the round's price, to the
  nearest microdollar, once per grant. A grant's price is its round's price by
  foreign key.
- **Split**: the charge divides exactly into provider earnings and the exchange
  fee; the fee rounds down. The outbox table refuses a charge whose two parts
  do not add up.
- **Hold**: taken once at entry, at the order's ceiling. `charged <= hold` is
  a database constraint on the order.
- **Not delivered, not charged.** Undelivered work costs the buyer nothing;
  the grant table refuses a charge with no delivery, and any charge that is
  not the grant's weighted tokens at its price.
- **Bounds.** A price that is held against or charged is at most 10^12 (a
  million dollars per billion weighted tokens). An order has at most a
  million requests, which together carry at most 10^15 weighted tokens in
  the worst case, so any grant, which is some of one order's requests, can be
  charged. An order's hold is at most 10^15 microdollars. An offer runs at
  most a million requests at once. The index level is at most 10^12 and a
  peg at most a hundred times the index. `pricing.py` and `lifecycle.py`
  refuse anything outside these and the schema repeats each bound on the
  column that stores it. A peg can still resolve above the largest price:
  it is refused where it would become a ceiling, and an offer priced above
  it can meet no bid.
- **What keeps a round inside the tables.** The auction (`clearing.py`)
  takes any integers and bounds nothing. A round fits because of what its
  book is built from. A bid's limit is at most its ceiling, and the round's
  price is never above a bid it fills. A bid's quantity is an order's open
  work and an offer's is its free capacity, the requests it can still take
  on, so no fill passes a million. An offer with nothing free stays out of
  the round, which includes one whose provider lowered its ceiling below
  what is already running. The round's totals are sums over the book and
  are stored as 64-bit integers. Building the book this way is the job of
  the transaction that writes a round, which is not built yet.

The ledger of record is unchanged and is touched a bounded number of times:
one hold per order, one charge per grant (a grant covers many requests), one
release per order. The exchange writes these as rows in
`spare_ledger_outbox`, each with an idempotency key, and a worker (not built
yet) applies them. Requests in a spare batch do not go through per-request
authorize and settle.

The outbox table bounds what the exchange can ask the ledger for. It allows
one hold and one release per order and one charge per grant, whatever key a
second attempt carries. A charge must name its grant's order and carry
exactly the amount that grant recorded, so only a settled grant with
delivered work can be charged. Triggers keep it that way over time: a settled
or lapsed grant never changes, and an outbox row is never deleted and changes
once at most, when it is marked applied. So a grant cannot be charged again
by removing its charge or requeueing it under another key.

## The exchange database

**Its own PostgreSQL instance, not the system of record.** Three reasons:

- *Isolation.* The system of record serves authorize and settle for every live
  request. A book is a queue with heavy churn, which that store is not built
  for. Nothing the exchange does may share fate with the request path.
- *Fit.* A round is one read of the open book, a sort, and a few hundred row
  writes in one transaction. Claims are `FOR UPDATE SKIP LOCKED`. Partial
  indexes keep both proportional to open work, not history. This is what
  PostgreSQL is good at, and the load is small: one round a minute per grade.
- *Blast radius.* The exchange reaches the ledger only through the outbox,
  which bounds what it can ask for, and the ledger applies a row once by its
  key, so a replay charges nothing twice. Losing the exchange database does
  lose the open orders and any instruction the ledger had not applied yet. A
  charge still waiting is never collected, and a release still waiting leaves
  its hold in place. So the service (not built yet) needs durable commits
  with a standby and point-in-time recovery, an outbox drained continuously
  so that window stays seconds wide, and holds that name their order so that
  they can be found and released from the ledger's side.

`schema.sql`, seven tables:

| Table | Holds |
| --- | --- |
| `spare_grades` | One row per grade. A round locks it, so one matcher clears a grade at a time. `halted` is the kill switch. |
| `spare_offers` | Provider offers: limit, ceiling, running count, status. |
| `spare_orders` | Buyer orders: ceiling and optional peg, deadline, the four quantities, hold and charged. |
| `spare_clears` | One row per round per grade: price, volume, imbalance, the operator's share. The tape. |
| `spare_grants` | Fills waiting to be run, claimed under a lease, then settled with what was delivered. Each carries its round's grade and price and both parties by foreign key. |
| `spare_ledger_outbox` | Hold, charge and release instructions for the ledger: one hold and one release per order, one charge per grant. |
| `spare_events` | The audit trail. A trigger refuses UPDATE, DELETE and TRUNCATE. |

What the tables refuse by themselves: an order state the lifecycle model
cannot reach; a round whose recorded volume is not the smaller of its
recorded demand and supply; a grant outside its round's grade and price, or
between one account's order and offer; a charge that is not the grant's
weighted tokens at its price; a second charge for a grant; any change to a
settled or lapsed grant, or to an outbox row beyond marking it applied; and a
stored price, peg, index level, order size, order hold, offer capacity,
grant size or grant usage above its bound. None of it can be sidestepped
with a NULL: PostgreSQL does not judge a foreign key or a CHECK for a row
with a NULL in it, so a column may be empty only where an empty value means
something (no peg, nothing traded, not yet claimed, not yet applied), every
other column is NOT NULL, and a test lists the ones that may be empty.

What they leave to the transaction that writes a round (step 2 below, to be
tested against the pure model): that an offer enters the round with its
free capacity, and not at all when it has none; that a round's totals are
the book's, and that its grants add up to its volume and its house volume;
that a grant's price is inside both limits and its quantity inside the
order's open work and the offer's free capacity; that an order's charged
total is the sum of its grants' charges; that a hold row carries the
order's hold and the release what is left of it, neither of which the
outbox checks; and that the release is written when the order is final.

Operating rules, from what goes wrong with queues in PostgreSQL: keep
transactions short (a long one holds back vacuum for every table), poll
instead of `LISTEN/NOTIFY`, and move finished rows out by time partition
before the tables grow (planned: settled grants and ledger instructions are
never deleted, so they leave by detaching a partition, and the unique keys
and foreign keys above will have to carry the partition key).

## How it runs (planned)

```
buyer ──batch + spare block──▶ gateway enclave ──order──▶ exchange ──hold──▶ ledger
                                     ▲                       │ every 60 s: clear
                                     │                       ▼
provider enclave ◀──requests── batch worker ◀──claim── grants
                                     │ report: delivered, tokens
                                     ▼
                                  exchange ──charge / release──▶ ledger ──▶ provider earnings
```

- **Entry.** `POST /api/beta/batches` with `model` set to a grade alias and a
  `spare` block (`max_price`, `finish_within`, `on_deadline`). The gateway
  stores the batch as it does today and registers the order.
- **Round.** A scheduled job per grade locks the grade row, reads the book,
  resolves pegs against the index, calls `clear`, and writes the round, its
  grants and its events in one transaction.
- **Run.** The batch worker inside the gateway enclave claims grants, the way
  it claims video jobs today, runs the requests against the provider's
  attested endpoint, and reports delivered counts and token totals per grant.
- **The request path is untouched.** No live request reads the exchange
  database or waits on a round. Spare work uses capacity the provider declared
  spare, behind its ceiling.

## Market data and integrity (planned)

- **Per round, public:** price, volume, demand and supply at the price, the
  operator's share. No identities.
- **Per day, public:** volume-weighted price, volume and rounds traded per
  grade, as its own series.
- **Audit:** every order, offer, round and grant event is appended in order.
  The engine is a pure function, so a round can be replayed from its inputs.
- **Bounds:** bids above 100% of index are refused; each grade can be halted;
  a buyer can cancel everything at once; a provider can pause.
- **Not allowed:** trading with yourself or an affiliate, bids or offers
  placed to be withdrawn, arranged trades, trading to move the published
  price. Signals to watch: accounts whose bids often set the price and rarely
  fill, small orders that keep trading just ahead of one large buyer, and
  fills between related accounts.

## Sealed batches (planned, in quill-cloud-proxy)

Batches are stored encrypted today under a key the cloud's key service
releases to approved gateway images. The goal is a batch the operator cannot
read even with cloud administrator rights:

- the client verifies the gateway's attestation and seals each request to a
  key that exists only inside attested enclaves;
- a job stays sealed while it waits, for hours or days;
- results are sealed to a key the buyer generated.

What stays visible is stated plainly: request counts and sizes, timing, the
grade, and token totals for billing. The provider's enclave sees the request
while it runs. The key-custody choice and the client change belong to the
gateway repository's design.

## What this change contains

- `clearing.py`: one round. `lifecycle.py`: an order's life, the status
  enums and an offer's free capacity. `pricing.py`: weighted tokens, pegs,
  charges, holds, the fee split. `schema.sql`: the exchange database.
- Tests: worked examples, property tests against independent definitions,
  exact-fraction checks for every money function, and schema tests against a
  real PostgreSQL (they run where `TR_CONFORMANCE_POSTGRES_DSN` is set, as CI
  sets it).

## Steps

1. This change: the rules and the schema.
2. The book on PostgreSQL: place, cancel, run a round, claim, report, expire,
   each one transaction, tested against the pure model.
3. The service and the internal routes; the `spare` block on batches; the
   grant claim in the gateway worker (quill-cloud-proxy).
4. The provider's offer screen, the buyer's order screen, the public tape.
5. Sealed batches.

## Decisions for the operator

- **Rate-card shape.** Cached 1, input 10, output 40 is a common list-price
  shape, not derived from the grade's members. It could be set per grade.
- **Price rule.** The rule above gives the room between an offer and a bid to
  the buyer (the lowest clearing price) and spares a lone buyer from bidding
  against itself. The alternatives: no exception (a lone buyer with a large
  batch pays its own limit), a midpoint (pays providers more, gives buyers
  more reason to shade), or a price per buyer (each pays the best bid it kept
  waiting: fewer reasons to shade, but two prices in one round).
- **Tie-break.** Deadline before arrival is unusual. Arrival only is the
  conventional alternative; smallest order first would finish more orders.
- **Fee.** The split takes any rate; none is chosen.
- **What a fill reveals.** The model, the provider, or both.
- **The operator's own capacity.** Whether it may be offered at all, and
  whether the published price should leave out rounds it supplied.
- **Missed deadlines.** Drop by default, or roll to the ordinary lane by
  default.
