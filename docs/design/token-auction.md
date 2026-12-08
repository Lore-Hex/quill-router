# Pool, the token auction: bids and offers for confidential inference

Status: design, plus the first pieces of code.
`src/trusted_router/token_auction/` holds the rules as pure functions (the
auction, an order's life, prices and charges), the schema of the exchange
database, the order book that writes to it, the read views, the worker that
applies the book's ledger instructions, and the service that runs the minute
tick. Nothing calls them yet: no route refers to the package and no job
runs it. The sections marked "planned" describe what is not built.

The product is called Pool. The code and the tables keep a neutral name
(`token_auction`, `auction_*`), and this document says "the auction" for
the mechanism.

## Why

Providers have confidential capacity that sits idle for part of every day, and
buyers have work that can wait: a minute, an hour, two days. Evaluations,
backfills, classification, document processing, an agent's background steps.
Today the only way to connect them is the ordinary price list. This design
lets a provider offer capacity through its dashboard at a price tied to the
grade index, and lets a buyer post work with a price limit and a deadline. The
buyer names a capability grade, not a model or a provider, and the work always
runs in confidential compute.

The same auction prices a shortage. A bid may be above the index, and when
there is less capacity than work the bids that pay most are served first, so
the round's price says what a token is worth that minute. The market is
therefore not only for idle capacity, and its price is published as its own
series beside the index.

Three things already exist and are reused, not replaced:

- **The batch API** (quill-cloud-proxy, `docs/design/batch-api.md`): batches of
  requests, stored encrypted, run by a worker inside the attested gateway. An
  order is a batch with one more block.
- **Grades**: the index publishes four capability grades, and the catalog has an
  alias for each (`trustedrouter/frontier`, `advanced`, `professional`,
  `efficient`).
- **Provider accounts and payouts**: the provider portal, earnings balances and
  the payout rail.

What is new is the part that decides who runs where, when, and at what price.

## What trades

| Term | Rule |
| --- | --- |
| Instrument | Work on one capability grade, run in confidential compute. Advanced, Professional and Efficient first: every grade with a member that a provider can serve in confidential compute. Frontier joins when one of its members can be. |
| Deliverable | Any model on the grade's published, dated list. The grade is a floor (quality, context length, output length, features), not a model. An order that needs more than the floor is refused at entry, so every offer in a grade can serve every order in it. |
| Quantity | Requests. One request occupies one slot of a provider's capacity until it finishes. |
| Unit of charge | The weighted token: a cached input token counts 1, an uncached input token 10, an output token 40. |
| Price | Microdollars per billion weighted tokens. Quoted to people as a percentage of the grade index. |
| Order type | Limit only, and the limit may be above the index. A bid is good until its deadline, from the next round (one minute) to 31 days out. |
| At the deadline | Work still open runs at the spot price, in confidential compute, unless the buyer chose to cancel it instead. |
| Naming | Nobody is named before a fill. The result names the model that ran, and the provider only if that provider opted in. |

One number prices everything: at price `p` the input rate is `10p`, the output
rate `40p` and the cached-input rate `p`, with no rounding between them. The
index quotes a blended token under its published mix (80 cached : 17 input :
3 output), which is 3.7 weighted tokens per token, so "100% of index" for a
grade at $133 per billion tokens is a price of 35,945,945: $0.359 per million
input tokens and $1.438 per million output tokens.

The mix is the index's own: it publishes 80 : 17 : 3 with every level and the
auction uses the same one, so a job with that mix pays the quoted percentage
of the index to within rounding. A peg rounds down to a whole price and each
grant's charge rounds to a microdollar, so a billion tokens in that mix at
100% of a $133 index, charged in one grant, cost $132.999997. What the index
does not publish is how much dearer an output token is than an input token.
The 1 : 10 : 40 shape (output four times input, cached a tenth of it) is a
common list-price shape and a choice, not a measurement of each grade's
members (see Decisions).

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
the requests it runs at once for the auction. Each round the offer's quantity
is the ceiling less the work already granted to it and not yet finished or
handed back, never below zero, and an offer with nothing free stays out of
the round. Capacity is taken when a round grants it, before any gateway has
claimed the work, and comes back when the grant settles or lapses. A provider
pauses and resumes its own offer; the exchange can suspend one. A provider
has one offer per model in a grade, and an offer's provider and model never
change. Withdrawing ends an offer: its row stays for the grants that name it,
and the model can be offered again as a new offer. An offer belongs to the
account of the provider user who posts it, and that account is paid for the
work the offer runs (see Money).

**Overload switches an offer off.** When a provider answers the auction's
requests with overload errors (HTTP 529, or another status it uses for the
same thing), the exchange pauses the offer itself, records why, and emails
the provider. The work goes back to the book at no cost while its order is
still working; if the order was canceled or expired meanwhile, the work
closes instead, as handed-back work always does (see An order's life). The
offer stays off until the provider turns it on again, after fixing what was
wrong; the exchange does not try it again on a timer (planned).

Bids and offers pegged to the index resolve through the same function, so
equal percentages meet unless the bid's ceiling binds. An offer whose price
is changed takes a new arrival priority, as on any exchange. An order's
price is not changed in place: its hold was sized for its ceiling, so a new
price means canceling it and placing a new order. If the index has not
published, pegged orders sit out; fixed ones still trade, and the round
records no index level.

## A round

Every grade clears at most once in a calendar minute: a job starts each
minute and runs one round per grade ("How it runs" gives the rule). A round
first expires what is past its deadline, then makes one call to
`clearing.clear(bids, asks)`:

1. Bids whose owner also has an offer in the round sit out. An account never
   trades with itself.
2. Bids are ranked by higher limit, then earlier deadline, then earlier
   arrival. Offers are ranked by lower limit, then earlier arrival.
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

A bid above the index is an ordinary bid. A buyer who needs the next round
can bid 120% of the index: it is served before every lower bid and pays the
round's price, never more than its limit. The price is above the index in
two cases: the dearest offer the round had to use is priced above it, or a
bid above it is left wanting and counts toward the price (the exception
below says when a buyer's own unfilled work does not). One request bid at
120% against one slot offered at 110% fills at 110%, with no bid left
wanting. Either case is what a shortage looks like, and that price is the
information the market exists to publish.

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
  the rounding of charges (half a microdollar for each grant in either
  outcome; see below).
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
  carries two. Two things follow. Bidding above your value can move an
  order onto other providers and so change its rounding: six requests that
  cost 1.25 each are charged 9 in grants of two, two and two, and 7 in
  grants of one and five. And a buyer can split work into tiny orders on
  purpose: a hundred orders of one request that costs 0.4 microdollars are
  charged nothing, where one order of the hundred is charged 40. Either
  way the most to be had is half a microdollar per grant, against about a
  thousand microdollars for an ordinary request at prices near the index.
- **A provider's own offers set the price a lone buyer pays.** A provider
  can offer most of its capacity low and a little of it high: 64 slots at 30
  and one at 49. A lone buyer with a hundred requests and a limit from 30 to
  48 fills 64 and pays 30. With a limit of 49 it takes all 65 and pays 49
  for each. That is a supply curve.
  Competition between providers is what holds it down, and a grade with one
  provider has none.
- **Against a lone buyer, offering below cost can pay.** The exception takes
  that buyer's waiting work out of the price, so an offer placed at the
  buyer's limit sets the price in its place. A provider has five slots that
  cost it 2 and three that cost it 6, and one buyer bids 5 for two requests
  and 3 for four. With the dear slots offered at 6, five requests clear at 2.
  With them offered at 3, six clear at 3: the provider loses 3 on the sixth
  and gains 1 on each of the other five. Under the textbook rule the buyer's
  own bid of 3 would already be the price, and the cheaper offer could only
  lose.
- **A buyer can claim an earlier deadline than it needs.** At a price the
  earlier deadline goes first, and the deadline is whatever the buyer says.
  A buyer who chose to cancel at the deadline pays nothing for work still
  open then, so one who could wait two days can ask for two hours, go ahead
  of every order at its price with a later deadline, and place the order
  again when it runs out. The default at the deadline, running the rest at
  the spot price, takes most of the point out of it: a deadline claimed
  early is then a deadline paid for.
- **An offer that is never delivered still moves the price.** A fill counts
  in its round whether or not the work is later done. One provider offers
  ten slots at 10; one buyer bids 60 for ten requests and another 40 for
  five. The round clears ten at 40. Add five slots at 10 from an account
  that will not serve them, and it clears fifteen at 10: the first buyer
  pays 10, and the grant of five lapses at no cost to whoever offered it.
  Only an admitted provider can offer. An offer whose grants lapse is a
  signal to watch and grounds to suspend it.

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
| Index-linked trades are kept out of the index they reference. | Auction prices are a separate published series and never an input to the grade index. | Pegged orders reference the index; an index fed by them would chase itself. |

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

The diagram leaves out three steps the model allows. A fill of the whole
order takes `new` straight to `filled`. Work handed back in full takes an
order back to `new`. And an order can be canceled while it is still
`pending_new`. A `filled` order whose work is all delivered is complete and
takes no cancel and no deadline.

- An order enters the book only when its hold has landed.
- Work a provider fails to deliver goes back to open at no cost, so `filled`
  can step back to `partially_filled`.
- Cancel is free and immediate for open work. Work already granted is not
  reopened: what is delivered is charged and what comes back is closed. The
  cancel is meant to withdraw the grants no gateway has claimed yet, so
  that only requests already running finish (planned).
- At the deadline, open work leaves the auction. By default it then runs at
  the spot price, the router's ordinary price for the grade; the buyer can
  choose at entry to cancel it instead. Either way the order expires here,
  and the run at the spot price is a separate purchase (planned): it has to
  keep the work in confidential compute, which the ordinary lane does not
  promise today, and it needs a funding check of its own (see Open
  problems). An order whose work is all granted has nothing to drop:
  the model lets it expire, and a round's expiry leaves it alone, because
  if any of that work comes back the order is open again and the next round
  expires it before anything can match.
- After cancel or expiry nothing reopens.
- The hold is released once, in one instruction, when the order is final:
  rejected, or completed, canceled or expired with none of its work still
  granted. Granted work is matched to a provider and not yet delivered or
  handed back, whether or not a gateway has started it. An order that still
  has open work keeps its whole hold however much has been delivered,
  because the next round can fill the rest. After a cancel or a deadline
  the release waits for the granted work, and until then the unused part
  stays held. The release is written for every final order, with no
  exceptions. Where the ledger refused the hold, the refusal is recorded on
  the hold's own row and the release moves no money. Where an order was
  canceled before its hold was answered, the hold can still land, and the
  release then returns it: that is why it is written all the same. A
  refused hold rejects the order only if it is still pending; an order
  canceled in the meantime stays canceled. All of it depends on the worker
  applying one order's instructions in the order they were written, which
  `ledger.py` does.

`lifecycle.OrderState` is this model. It can be built only in a state its
steps can reach, and the database's CHECK constraints accept exactly the
same states: tests try every combination of status and quantities, up to
eight units against the constructor and up to three against PostgreSQL,
and compare what each accepts with the reachable set.

## Money

All arithmetic is in integers, and the code refuses a number that is not
one: a float, even 2.0, or a true/false value. Nothing is rounded except
where a rule below says so.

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
  most a million requests at once. A deadline is at most 31 days after the
  order arrives. The index level is at most 10^12 and a peg at most a
  hundred times the index. `pricing.py` and `lifecycle.py`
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
  what is already running. The round's totals (its volume, and the demand
  and supply at its price) are sums over the book, at most a million for
  each order or offer, and are stored as 64-bit integers. So they fit while
  a side of the book has fewer than about nine trillion entries (2^63
  divided by a million). The transaction that writes a round checks it.
  It first closes the orders past their deadline, then adds up both sides.
  If either total is too large it writes no round and no grants, records a
  `round_refused` event with the totals, and returns a refused result. The
  closed orders and their releases stay committed, so a book too large to
  clear still lets go of the money it holds.

The exchange asks the ledger for three things: one hold per order, one
charge per grant that cost anything, and one release per order. It writes
them as rows in `auction_ledger_outbox`, each with an idempotency key, and a
worker (`ledger.py`) applies them. A grant whose charge rounds to zero gets
no charge row. Neither does a grant whose requests were delivered with no
tokens at all, which is how requests the provider refused as invalid are
reported: the work counts as done and nothing is charged. Requests in an
auction order do not go through per-request
authorize and settle. A grant usually covers many requests, but a round can
split an order into grants as small as one request, so the charges are
bounded by the order's requests and not by a constant.

Every row moves money through an account's own balance, with calls the
ledger already has, and no reservation:

- **The hold is a debit.** When the order is placed, the whole hold is
  taken out of the buyer's balance with the ledger's guarded debit, the
  call that takes the identity-check fee. It refuses to overdraw, it is
  applied once for its event id, and it leaves a movement of kind
  `auction_hold`. A debit the ledger refuses is a refused hold, and the
  ledger remembers the refusal under the same event id: every later
  attempt at that hold is refused, whatever the balance has become.
- **A charge pays the provider.** The buyer's money left with the hold, so
  nothing moves on the buyer's side. The provider's share, which is the
  charge less the exchange's fee, is credited once to the balance of the
  account that owns the offer, which is the account of the provider user
  who posted it: the same kind of balance a buyer pays from.
  The fee stays with the exchange and is credited to nobody. The split was
  written on the charge row when the grant settled, so a later change of
  the fee does not touch work already done.
- **The release is a credit.** When the order is final, what is left of
  the hold goes back to the buyer once, the way the ledger already returns
  an escrowed transfer. Nothing is returned for a refused hold or for a
  release of zero.

So the ledger writes the buyer's balance at most twice per order however
many grants the order has (not at all for a refused hold, once when the
charges use the whole hold), and the provider's at most once per settled
grant (not at all when the provider's share is zero); nothing has to
outlive a request's reservation. What this choice costs:

- The buyer's balance shows the hold as gone, not as reserved, until the
  order ends. The order screen has to show held money from the exchange's
  own rows.
- The hold does not pass through an API key, so a key's spending limits do
  not see it. Until they do, an order from a key with a limit is refused.
- Auction spending is not booked as usage on the buyer's balance, and a
  provider's proceeds arrive as an ordinary credit. Activity, statements
  and the provider's earnings screen come from the requests' own records
  and from the charge rows; in the ledger these movements are told apart
  only by their event ids, which begin `auction_hold:` for a hold and
  `auction:` for a provider's proceeds and for a returned hold.
- A returned hold or a provider's proceeds are incoming money to the
  ledger, so like any credit they first repay a negative balance or a
  reversed payment.
- The first answer to a hold is the only one. The ledger answers a hold
  once for its event id, accepted or refused, and gives every later
  attempt the same answer, so a hold refused for a short balance cannot
  become a debit after a top-up. Any number of workers may therefore act
  on an order's rows at once: a second worker's calls are replays that
  move nothing. When the ledger cannot read the whole balance it records
  nothing and the hold waits for a later pass.
- A provider's proceeds can be spent as soon as they land. Before a
  balance can be paid out, proceeds from work that was bought with money
  later reversed need a rule: a waiting period, or a claw-back.
- One order's rows are applied in the order written. A charge that cannot
  be paid (the provider's account cannot be credited) therefore keeps that
  order's release waiting until it can; it is logged as an error with what
  an operator needs to act on it.

The outbox table bounds what the exchange can ask the ledger for. It allows
one hold and one release per order and at most one charge per grant,
whatever key a second attempt carries. A charge must name its grant's order and carry
exactly the amount that grant recorded, so only a settled grant with
delivered work can be charged. Triggers keep it that way over time: a settled
or lapsed grant never changes, and an outbox row is never deleted and changes
once at most, when it is marked applied. So a grant cannot be charged again
by removing its charge or requeueing it under another key.

**Event ids name their database.** The ledger remembers every event id
for ever. An order's id is chosen by its caller, and a grant's id starts
with a round number that counts up inside the exchange database. A
database that was dropped and created again would count from the start
and, without more, repeat the ids of its first grants; the ledger would
take their payments for ones already made. Two things prevent that. The
schema writes one random identity when it is first applied
(`auction_book_identity`, twelve hexadecimal characters from the
server's strong random source, never changed afterwards), and the worker
puts it in every event id: `auction_hold:<identity>:<order id>` for a
hold, `auction:<identity>:charge:<grant id>` for a provider's proceeds,
`auction:<identity>:release:<order id>` for a returned hold. And every
grant id ends in a random part of its own, because an identity does not
help a database that is restored to an earlier moment: it keeps its
identity, its round counter goes back, and later rounds would otherwise
give new grants the ids of grants from the lost rounds.

A database restored from a backup keeps its identity, by design: the
ledger already holds the events of the restored rows, and applying them
again moves nothing. That makes a restore safe only for what was
finished before the backup was taken. A restore to an earlier moment
puts the book behind the ledger, and no identifier repairs that: see
"Restoring the exchange database to an earlier moment" under Open
problems. A copy of a database that already holds the row
keeps it too, which is right only while the copy carries on the same
book: a new book is always a new database with the schema applied to
it, never a copy that was emptied. A database created empty gets a new
identity when the schema is first applied. What no identity can do is
make a caller's order id new: an order id must never be used twice,
before or after a restore.

A new order's id is at most 128 bytes, which keeps the longest event id
at 157 characters; the narrowest ledger column that stores one holds
160, and the worker checks the length again before every ledger call.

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
  its hold in place. So a deployed exchange needs durable commits
  with a standby and point-in-time recovery, an outbox drained continuously
  so that window stays seconds wide, and holds that name their order so that
  they can be found and released from the ledger's side.

`schema.sql`, eight tables:

| Table | Holds |
| --- | --- |
| `auction_grades` | One row per grade. A round locks it, so one matcher clears a grade at a time. `halted` is the kill switch. |
| `auction_offers` | Provider offers: limit, ceiling, count of granted work, status, why the exchange paused it, whether the provider is named. |
| `auction_orders` | Buyer orders: ceiling and optional peg, deadline, the four quantities, hold and charged. |
| `auction_clears` | One row per round per grade: price, volume, imbalance. The tape. |
| `auction_grants` | Fills waiting to be run, claimed under a lease, then settled with what was delivered. Each carries its round's grade and price and both parties by foreign key. |
| `auction_ledger_outbox` | Hold, charge and release instructions for the ledger: one hold and one release per order, at most one charge per grant, and whether a hold was refused. |
| `auction_events` | The audit trail. A trigger refuses UPDATE, DELETE and TRUNCATE. |
| `auction_book_identity` | One row: this database's identity, written when the schema is first applied. A trigger refuses UPDATE, DELETE and TRUNCATE. |

What the tables refuse by themselves: an order state the lifecycle model
cannot reach; a deadline that is not after the order arrived, or is more
than 31 days after it; a round whose recorded volume is not the smaller of
its recorded demand and supply; a grant outside its round's grade and
price, or between one account's order and offer; a charge that is not the
grant's weighted tokens at its price; a charged total above zero on an
order none of whose work is done; a settled grant that names no gateway; a
second offer of a model by a provider in a grade while the first is not
withdrawn; a pause cause on an offer that is not paused; a refusal recorded
on an outbox row that is not an applied hold; a second charge for a grant;
any change to an offer's id, grade, owner, provider or model, to a settled
or lapsed grant, or to an outbox row beyond marking it applied (and, for a
hold, refused); and a stored price, peg, index level, order size, order
hold, offer capacity, grant size or grant usage above its bound. None of it
can be sidestepped with a NULL. A CHECK passes when its condition comes out
unknown, which a NULL in one of its columns can cause, and a foreign key is
not looked up when one of its own columns is NULL. So a column may be empty
only where an empty value means something (no peg, nothing traded, not yet
claimed, not yet applied), every other column is NOT NULL, and a test lists
the ones that may be empty.

What they leave to the order book (the next section), which is tested
against the pure model: that an offer enters the round with its
free capacity, and not at all when it has none; that a deadline is at
least a minute away when the order arrives (the service's clock and the
database's differ by a little, so the table checks only that it is after
the order's arrival); that the book is small enough for the round's
totals; that a round's totals are the book's, and that its grants add up
to its volume; that a grant's price is inside both limits and its quantity
inside the order's open work and the offer's free capacity; that an
order's charged total is the sum of its grants' charges; that a hold row
carries the order's hold and the release what is left of it, neither of
which the outbox checks; that the release is written when the order is
final; and that a withdrawn offer is not revived.

Operating rules, from what goes wrong with queues in PostgreSQL: keep
transactions short (a long one holds back vacuum for every table), poll
instead of `LISTEN/NOTIFY`, and move finished rows out by partition before
the tables grow (planned: settled grants and ledger instructions are never
deleted, so they leave by detaching a partition; which key to partition on
is under Open problems).

## The order book

`book.py` is the only code that writes to the exchange database. Each of its
public methods is one transaction. It decides nothing itself: who trades, at
what price, what an order's state becomes and what a grant costs all come
from `clearing.py`, `lifecycle.py` and `pricing.py`. The book reads rows,
calls the rules, and writes what they say.

- **Offers:** place (an offer starts paused), resume, pause, withdraw,
  change the limit or the capacity, and the exchange's own suspension.
- **Orders:** place (the same order id with the same values is a replay, and
  a batch has one order), record the ledger's answer to the hold, cancel.
- **Rounds:** `run_round` closes the orders past their deadline, builds the
  book, calls `clear`, and writes the round, its grants and its events. On a
  halted grade it only closes orders.
- **Grants:** claim under a lease, renew the lease, settle with what was
  delivered, and lapse the ones whose lease ran out or that nobody claimed.
- **Ledger instructions:** read the ones not applied yet, a page at a time
  after a given instruction, and mark one applied.

**Locks.** Always taken in one order: the grade, then grants, orders, offers
and outbox rows, and within a table by ascending id. There are two
exceptions. Claims take grants oldest first. And a lapse sweep ends by
looking for one more grant it could lapse, which takes a grant after it has
taken orders and offers. Both are safe because a claim and a lapse sweep
skip any grant another transaction holds, so neither ever waits for one. A
round takes its grade's row without waiting, so a second round for the same
grade is refused, not queued.

**One clock.** Every stored time is the database's, and every decision that
depends on the time reads the clock when it is made, not when its
transaction began. A round reads the clock once, after it holds the grade's
lock, and uses that reading for the deadline cutoff, the round's time, its
grants and its events. So a round whose transaction began early and was then
delayed cannot record a time before a round that finished ahead of it, and
it is refused if the clock has not passed the grade's last round. The round
job's rounds are refused as well when that reading lies in the same UTC
calendar minute as the grade's last round. A claim
and a lease renewal read the clock after they hold the grant, so a lease
runs its full length from the moment it is given. An order's life starts
when the order is written: a placement that stalls still gets its whole
lifetime, and cannot take an earlier deadline than an order that arrived
before it. A lapse sweep reads the clock when it picks its grants and again
when it reports whether more are waiting.

**Leases.** A lease that has run out makes a grant eligible for the lapse
sweep. It does not by itself refuse the gateway that holds the grant: until
the sweep takes the grant, that gateway can still settle it or renew it, and
whichever of the two locks the grant first decides. This is deliberate. Work
that finished a moment after its lease ran out is still paid for, and no
other gateway can have claimed the grant in between, because only a lapse
gives its work back to the order.

**Bounds.** Every count, limit and duration has a bound that is checked
before any SQL runs. Text has to be text the database can store and index:
valid UTF-8 with no NUL, at most 255 bytes for an identifier and 1,000 for a
reason; a new order's id and the API key hash it carries are at most 128
bytes each. So a bad argument is a rule error and never a database error. A
lease is at most an hour and can be renewed. A claim takes at most 1,000
grants. A lapse sweep takes at most 1,000 (500 unless asked) and says
whether more are waiting.

**What the book leaves to its callers.**

- *The hold has to cover the work.* `settle_grant` refuses a charge larger
  than what is left of the order's hold. It cannot shrink the charge, because
  the table requires a charge to be exactly the grant's weighted tokens at
  its price. So the caller sizes the hold from the order's actual requests at
  its limit (`pricing.order_hold_microdollars`), enforces each request's
  token ceilings when it runs them (reasoning output included), and reports
  only what was delivered. Otherwise delivered work cannot be charged, the
  grant lapses, and the work is run again unpaid.
- *One order's ledger instructions are applied in order, and each event
  id moves money at most once.* A ledger call can be made more than once
  for one event id (two workers that read the same row both call), and the
  later call is a replay. Reading the pending instructions
  claims nothing, so two workers can read the same row. The book refuses
  to mark one applied ahead of an earlier one, and answering a hold or
  marking a row a second time with the same result is a replay. What
  keeps the money right is the ledger: it applies an event id once and
  remembers a refused hold, so a second worker's call moves nothing.
- *The cursor over pending instructions is a place inside one pass.* An
  instruction's id is allotted when its row is written, not when its
  transaction commits, so a lower id can appear after a reader has
  passed it. A reader starts every pass from the beginning and uses the
  cursor only to continue that pass.
- *A hold is answered, not marked.* The pending instructions include
  holds. A hold is closed by recording the ledger's answer
  (`record_hold_result`); marking it applied is refused.
- *A refused hold's release moves no money.* An order whose hold the ledger
  refused still gets a release, and that row carries the whole hold as its
  amount, because a release is always the hold less the charges. Nothing was
  taken, so the worker marks that release applied without sending it to the
  ledger.
- *A sweep repeats while more is waiting.* Lapsing is batched, so whoever
  schedules it calls again when the result says more remain. The result
  counts only grants that no other transaction held at that moment; the next
  scheduled sweep takes the rest.
- *A canceled order's granted work still finishes.* Cancelling closes the
  open work at once. Work already granted is settled or lapses as usual, and
  the release is written when the last of it does.

## How it runs (planned)

```
buyer ─batch + pool block────▶ gateway enclave ──order──▶ exchange ──hold──▶ ledger
                                     ▲                       │ every 60 s: clear
                                     │                       ▼
provider enclave ◀──requests── batch worker ◀──claim── grants
                                     │ report: delivered, tokens
                                     ▼
                                  exchange ──charge / release──▶ ledger ──▶ provider earnings
```

- **Entry.** `POST /api/beta/batches` with `model` set to a grade alias and
  a `pool` block (`max_price`, `finish_within`, `on_deadline`). The
  gateway stores the batch as it does today and registers the order,
  with the lookup hash of the API key that placed it: the order keeps the
  hash for the buyer's usage record, and no rule of the auction reads it.
  `finish_within` runs from one minute (the next round) to 31 days; the
  screens offer 1, 5 and 15 minutes, 1, 2, 4, 8, 24 and 48 hours, 7 days and
  a month. An order of a week or a month is kept as long as the exchange can
  keep it and no longer: a change to the grade's list, a halt or a gateway
  release can end it early, and the buyer is told. A single chat request can
  carry the same block, which makes it an order of one (planned).
- **For agents.** The block is the whole interface: a grade alias, a price
  as a percentage of the index, how long the answer can wait, and the
  default that work still open at the deadline runs at the spot price. A
  limit is a percentage of the grade's index applied through the auction's
  rate card, not a discount on a model's list price. The two differ by model
  and by token mix, so a bid at or below the index does not bound a job's
  cost by the ordinary call's: at a $133 index the auction's rate at 100% is
  $0.359 per million input tokens, and a member that lists input at $0.10 is
  cheaper for an input-heavy job. The instructions give the rate card in
  dollars at the current index, so that an agent can compare before it bids
  (Decisions lists a cap at the ordinary price as open). They are one short
  page and a line in the catalog's machine-readable description (planned,
  with the routes).
- **Round.** A scheduled job runs once a minute and, for each grade, locks
  the grade row (`FOR NO KEY UPDATE NOWAIT`: it does not hold up new orders,
  and a second round that finds the row locked fails at once instead of
  waiting), reads the book, resolves pegs against the index, calls `clear`, and
  writes the round, its grants and its events in one transaction.
- **One round per grade per calendar minute.** The book decides it, under
  the grade lock, from the database clock: a round asked for in the same
  UTC calendar minute as the grade's last round is refused and writes
  nothing. Two rounds a few seconds apart on either side of a minute
  boundary both clear; two rounds forty seconds apart inside one minute do
  not. The rule is a keyword of `run_round` (`once_per_minute`) that the
  round job always passes; a round driven by hand without it, as the tests
  do, has no time rule. There is no interval setting.
- **When the job starts.** The scheduler fires at the top of the minute and
  the job's own start is usually a few seconds late, rarely a little early.
  A job that starts in the last five seconds of a minute waits for the
  boundary, so that it clears the minute it was meant for; any other start
  runs at once. A job that starts very late clears the minute it finds
  itself in, and the minute it missed has no round.
- **Off, misconfigured, failed.** With `TR_AUCTION_ENABLED` false the round
  job logs that it is disabled and exits 0 without a heartbeat, and the
  schema job, which is run by hand, exits 1 having done nothing; neither
  connects to anything. Enabled with no exchange database named is a
  configuration error, not "off": both jobs exit 1 and the settings refuse
  to load. The round job exits 1 without a heartbeat when every part of
  the tick failed, and 0 otherwise, with a heartbeat if one could be
  written; any failure is logged at ERROR with the report. Its report line
  and the schema job's line carry the book's identity, so that a log shows
  which database a job acted on.
  A heartbeat that cannot be written is logged and does not change the
  exit code: the missing heartbeat is the signal. The heartbeat is written
  through the credit store, so when that store cannot be opened the rounds
  and the sweep still run, the job exits 0, and no heartbeat is written.
- **What the logs can carry.** The exchange's own code never logs or
  reports exception text. Its lines carry fixed event names, fixed reason
  codes, an exception's type name and a code location. A failed connection
  attempt and a failed check of a connection at checkout are replaced by
  a fixed error (fixed text and the original type name) before the
  connection pool logs them, and the round job logs a heartbeat it could
  not write as a fixed event. One thing is not sanitized: what the
  database driver itself logs while it discards a connection that is
  already broken, a rollback that fails on a dead connection for example.
  That is the driver's text. It can contain the driver's and the server's
  error text for an established connection. It does not contain a
  password, a token or a connection string.
- **Run.** The batch worker inside the gateway enclave claims grants, the way
  it claims video jobs today, runs the requests against the provider's
  attested endpoint, and reports delivered counts and token totals per grant.
- **The request path is untouched.** No live request reads the exchange
  database or waits on a round. Auction work uses the capacity a provider
  offered, behind its ceiling.
- **Where it runs.** One service, `trusted-router`, runs the combined
  surface today (docs/operations/service-surfaces.md): it serves the
  console, the provider portal and the gateway-facing internal routes, and
  there is no separate internal service. Its account is the one with a
  login on the exchange database, which it reaches over Direct VPC egress.
  `trusted-router-public` runs as another account and cannot reach the
  exchange database. So the round job and the schema step have to run as
  the control surface's account, and the public service cannot read the
  tape from the exchange database. How the public tape reaches it is open.

## Market data and integrity (planned)

- **Per round, public:** price, volume, demand and supply at the price. No
  identities.
- **Per day, public:** volume-weighted price, volume and rounds traded per
  grade, as its own series.
- **Audit:** every order, offer, round and grant event is appended in order.
  The engine is a pure function, so a round can be replayed from its inputs.
- **Bounds:** a bid pegged to the index may be up to a hundred times it
  (`MAX_PERCENT_BPS`). A bid with a fixed price is bounded only by the
  ceiling on any price (`MAX_PRICE`), whatever the index is, so checking a
  fixed price against the index at entry is left to order entry (planned).
  Each grade can be halted; a buyer can cancel everything at once; a
  provider can pause.
- **Not allowed:** trading with yourself or an affiliate, bids or offers
  placed to be withdrawn, arranged trades, trading to move the published
  price. Signals to watch: accounts whose bids often set the price and rarely
  fill, small orders that keep trading just ahead of one large buyer, fills
  between related accounts, offers whose grants lapse undelivered, a
  provider's dear offer that trades only against a lone buyer, and orders
  that expire and come straight back with a short deadline.

## Sealed batches (planned, in quill-cloud-proxy)

Batches are stored encrypted today under a key the cloud's key service
releases to approved gateway images. The goal is a batch the operator cannot
read even with cloud administrator rights:

- the client verifies the gateway's attestation and seals each request to a
  key that exists only inside attested enclaves;
- a job stays sealed while it waits, however long;
- results are sealed to a key the buyer generated.

What stays visible is stated plainly: request counts and sizes, timing, the
grade, and token totals for billing. The provider's enclave sees the request
while it runs.

Decided: the key is held by enclaves and passed from enclave to enclave. It
is created inside a gateway enclave, and a running enclave hands it to
another only after checking that enclave's attestation against the signed,
publicly logged release list; that check is part of the measured code. No
cloud key service can release it, so no cloud administrator can. What that
leaves is the release list itself: whoever can add an image to it can add
one that hands the key out, and a public log makes such a release visible,
not impossible. So what this design supports as it stands is that nobody,
the operator included, can read a job without first publishing a release
that does it. Saying "cannot" needs a rule for who may authorize a new
recipient of the key: an independent signer, a waiting period before a new
release may receive it, or the buyer's consent. That rule is open (see
Decisions). The cost of this custody is that if every enclave stops at once
the key is gone, and queued jobs have to be submitted again. The scope is
every batch, not only auction orders: text, image and video jobs are all to
be sealed this way. The protocol and the client change belong to the
gateway repository's design.

## What is built

- `clearing.py`: one round. `lifecycle.py`: an order's life, the status
  enums and an offer's free capacity. `pricing.py`: weighted tokens, pegs,
  charges, holds, the fee split. `schema.sql`: the exchange database.
  `book.py`: the order book, the transactions that write to it.
  `views.py`: what the screens and the public tape read. `ledger.py`: the
  worker that applies the ledger instructions. `service.py`: the
  connection pool, the index level a round clears against, and the
  minute tick (a round per grade, the sweep of lapsed grants, a pass of
  the ledger worker). `schema_cli.py` and `tick_cli.py`: the two job
  entry points, which apply the schema and run one tick.
- Tests: worked examples, property tests against independent definitions,
  exact-fraction checks for every money function, and schema tests against a
  real PostgreSQL (they run where `TR_CONFORMANCE_POSTGRES_DSN` is set, as CI
  sets it). The order book's tests run against the same PostgreSQL: each
  method's refusals, races between two connections, and seeded random
  sequences of operations whose every result is compared with what the pure
  rules predict. The views, the ledger worker and the service are tested
  against it too.
- Nothing calls any of it yet. No route refers to the package and neither
  entry point is deployed as a job. The settings are off by default
  (`TR_AUCTION_ENABLED` is false and no database is named), and with them
  off the tick logs that it is disabled and exits 0 ("How it runs" says
  what each job does when it is off or misconfigured). The fleet monitor knows
  the tick's heartbeat name and shows no row for it until a first
  heartbeat is recorded.

## Steps

1. The rules and the schema (done).
2. The book on PostgreSQL: place, cancel, run a round, claim, report, expire,
   each one transaction, tested against the pure model (done). The read
   views, the worker that applies the ledger instructions, and the service
   that runs the minute tick (done).
3. The internal routes; the `pool` block on batches and
   on single requests; the run at the spot price at a missed deadline; the
   grant claim in the gateway worker (quill-cloud-proxy); the pause on
   overload errors and the email that goes with it.
4. The provider's offer screen, the buyer's order screen, the public tape,
   and the page of instructions for agents.
5. Sealed batches, for every kind of batch.

## Open problems

Review turned these up. Each belongs to the step that builds the part it
concerns.

- **Restoring the exchange database to an earlier moment.** A failover
  to the standby of the regional pair is not a restore: it loses nothing
  that was committed. A deliberate restore to an earlier moment is an
  operator action outside what the code guarantees. The ledger then
  holds events the book no longer knows, and it answers each event id
  once, so after a restore an event id repeats safely only for an
  instruction that was already applied when the backup was taken. A
  restored book that simply carried on would go wrong without a trace,
  because every ledger call is answered and every row is marked applied:
  - The release of an order that was not final at the restored moment
    has the event id of the release the lost history may already have
    applied. The ledger keeps the first: a second release moves nothing,
    whatever its amount. If the restored order ends up charged less than
    in the lost history, the buyer gets back less than the restored book
    says. If it is charged again, its providers are paid for work no
    hold covers, and the platform bears that, for one order at most its
    hold.
  - The charge of a grant that existed at the restored moment and was
    settled in the lost history has that settlement's event id, so a
    second settlement pays its provider nothing, whatever it reports. A
    grant made after the restore has an id of its own and is paid.
  - An order placed in the lost interval has no row any more, so its
    hold stays debited until someone returns it by hand.

  In every case a buyer is debited one hold for an order and no more.
  The operating rule: the market is switched off before any restore, and
  a restored book is not switched on until every order that was not
  final and every grant that was not settled at the restored moment has
  been reconciled with the ledger by hand. A test pins the first case.
  What is missing is a fence that detects a restore: the worker keeps
  its highest applied outbox id for each book identity in the credit
  store, and a tick that finds the book behind that mark applies
  nothing, halts every grade and fails without a heartbeat. The fence is
  an increment of its own, required before the market is opened beyond
  the allow-listed test workspaces, not before the first production
  test. It needs three decisions: how long the mark lives, how an
  operator lifts the fence after reconciling, and whether claims and
  settlements stop too.
- **What the ledger still lacks.** Holds, releases and a provider's
  proceeds all move through account balances (Money), which needed
  nothing new. Still missing: paying a balance out, which is planned
  through the payout rail the earnings screen already uses; a kind of its
  own for auction movements, so that reports need not read event ids; a
  hold that counts against the key that placed the order; one credit per
  provider per pass in place of one per grant, if a busy provider's
  balance row becomes contended; and, for an order of a week or a month,
  whether its whole ceiling stays debited the whole time or a hold is
  taken for a shorter window and renewed, with the order ended when a
  renewal is refused, which is one reason such orders are kept only as
  long as they can be.
- **Refused holds, retries and races.** An outbox row is marked once, with
  `applied_at`, when the ledger has given its final answer, and a hold row
  records in `refused` whether that answer was no. A hold the ledger
  refuses for lack of funds is marked applied and refused, and the order
  is rejected in the same step if it is still pending; an order canceled
  in the meantime stays canceled. A failure that is not final, such as a
  timeout, leaves the row unmarked, and the next pass tries it again:
  every pass starts from the first unapplied row. A pass counts as failed
  every instruction it could not confirm, which is not the same as every
  row still pending: when the write that marks a row commits and only its
  acknowledgment is lost, or this pass meets an error while another worker
  completes the row, the pass reports a failure and the row is applied.
  Nothing is stored about attempts; a row that keeps failing is counted and
  logged on every pass. Keeping a count of attempts and the time of the next
  one beside the row is future work. A cancel can arrive while the hold of a `pending_new` order is
  still on its way. The release written for every final order covers that,
  provided the worker applies one order's rows in the order they were
  written. The alternative is to take the hold in the request that places
  the order, before the order is written: no order then waits on a hold,
  at the price of a ledger call on the way in.
- **Locks.** A round locks its grade row `FOR NO KEY UPDATE`, which keeps
  a second matcher out and lets new orders and offers in. A test shows
  both, and that `FOR UPDATE` would keep new orders out. The order book
  takes its locks in one order to stay clear of deadlocks: the grade, then
  grants, orders, offers and outbox rows. An offer's count of granted work
  is one row that every round, every settlement and every lapse for that
  offer updates: capacity is taken when the round grants it, not when a
  gateway claims it, or a second round would grant the same slot again. If
  a busy offer makes the row a bottleneck, the count can be derived from
  the offer's grants that are offered or claimed.
- **Retention.** Settled grants and ledger rows are to leave by partition.
  PostgreSQL requires the partition key in every unique key, and the
  outbox's limits (one hold and one release per order, one charge per
  grant) are unique keys. So the key has to be a value that every row of
  an order shares, such as the order's creation time, carried on its
  grants and ledger rows and tied to the order by the foreign key. An
  order's rows then leave together and the limits still hold. That settles
  the unique keys only. Foreign keys are not settled: a detached partition
  keeps its foreign keys, and PostgreSQL refuses to detach a partition that
  rows elsewhere still reference. How the archive handles them (the order
  in which partitions leave, or dropping the keys on a partition before it
  goes) is still to be designed.
- **Which grant runs first.** Nothing orders a claim unless the claim asks,
  so the claim says `ORDER BY created_at, grant_id` with `FOR UPDATE
  SKIP LOCKED`, and the index on unclaimed grants serves that order. A
  claim for one grade, or for one order, reads its own index of unclaimed
  grants in the same order, so that it does not read another grade's or
  another order's grants on the way. A
  round's grants share one creation time, so within a round they then go
  in id order, apart from any that another gateway has locked. If
  gateways, and not capacity, are what work waits for, a grant should
  carry its order's deadline and be claimed earliest first. The indexes on a grant's offer
  and on its round come with the readers that need them (the provider's
  screen, the tape).
- **Sizing a hold without knowing the model.** The hold is a ceiling on
  the order's weighted tokens, and the buyer does not know which model
  will run. The members of a grade count tokens differently, and a model
  that reasons spends output tokens the buyer never sees. The ceiling has
  to be stated in the grade's terms and enforced by the gateway as it runs
  each request. For a sealed batch only the gateway's enclave can count.
- **Running at the spot price at the deadline.** It is the default, so it
  has to exist before the first order is taken. The run has to stay in
  confidential compute, and the ordinary lane's grade aliases promise no
  privacy floor today, so it needs a route limited to confidential
  providers and a rule for which of the grade's models it picks. It needs
  a funding check of its own, because the hold was sized at the order's
  limit and the spot price can be higher: the buyer has to have agreed to
  a ceiling for it, or the work is canceled and the buyer told. In a
  shortage there may be no capacity at the spot price either, and then
  the work fails the way an ordinary request does. And expiry has to run
  for a halted grade, where no round does.
- **Overload and the switch-off.** The rule is simple to state and needs
  numbers: which answers count (529, and 503 or 429 where a provider uses
  them for the same thing), how many in how long, and whether one bad
  minute should take a provider out until somebody acts. The email needs
  an address the provider confirmed, and one message per switch-off, not
  one per error.
- **An order of one request and one minute.** A chat request that waits
  for the next round is held open by the gateway for up to a minute, then
  runs on its grant or at the spot price. That is a connection held per
  waiting request, a different load from a batch that sits in storage,
  and it needs a limit of its own. Rounds could also run more often than
  once a minute in the grades where such orders are common.
- **Sealed batches that wait.** A sealed order can wait up to a month. The
  key that opens it has to outlive a gateway release and work for
  whichever replica claims the grant, and the operator must not be able to
  use it. With the key held only by enclaves, every release has to hand it
  to the next before the last old enclave stops, and a month is many
  releases; an order that long is one more thing a full stop loses. That
  design belongs to the gateway repository.

## Decisions

Decided by the operator (2026-12-05):

- **The name is Pool.** The parallel is an electricity pool: generators
  offer capacity into it, and each interval clears at one price. The word
  also says what is pooled: models, by grade, and providers.
- **Bids above the index** are allowed. The auction is where a shortage is
  priced.
- **The rate card** uses the index's mix.
- **What a fill reveals:** the model, in each result. The provider stays
  hidden unless it opts in.
- **Missed deadlines:** the work runs at the spot price unless the buyer
  chose to cancel it.
- **Deadlines** run from the next round to a month. A week or a month is
  kept only as long as the exchange can keep it.
- **Overload:** an offer that answers with overload errors is switched off,
  the provider is emailed, and only the provider switches it on again.
- **Grades:** Advanced, Professional and Efficient at launch.
- **Who sells:** the operator sells no inference in this market. Only
  admitted providers offer.
- **Sealed batches:** the key is held by enclaves, and every kind of batch
  is to be sealed.

Decided by the operator (2026-12-06):

- **The fee is 5.5%** of each charge. It comes out of the provider's
  share: the buyer pays the round's price and nothing on top.
- **Money moves through the account's own balance.** A buyer's hold comes
  out of it and what is left goes back to it; a provider's proceeds are
  credited to it. Paying a balance out comes later, through the payout
  rail.
- **The exchange has its own PostgreSQL**, with a standby.

Decided by the operator (2026-12-07):

- **The request block is named `pool`.** The package, the tables and this
  file keep their working names (`token_auction`, `auction_*`).
- **Who is paid:** the account of the provider user who posts the offer.

Still open:

- **Rate-card shape.** Cached 1, input 10, output 40 is a common list-price
  shape, not derived from the grade's members. It could be set per grade
  once the index publishes each grade's own relation.
- **Price rule.** The rule above gives the room between an offer and a bid to
  the buyer (the lowest clearing price) and keeps a lone buyer from bidding
  against itself. The alternatives: no exception (a lone buyer with a large
  batch pays its own limit), a midpoint (pays providers more, gives buyers
  more reason to shade), or a price per buyer (each pays the best bid it kept
  waiting: fewer reasons to shade, but two prices in one round).
- **Tie-break.** Deadline before arrival is unusual, and a buyer who cancels
  at the deadline can claim one it does not need. Arrival only is the
  conventional alternative and cannot be claimed; smallest order first would
  finish more orders.
- **Rounding.** A charge rounds to the nearest microdollar per grant, and an
  exact half rounds up, in the provider's favor. A buyer who splits work
  into tiny orders can shave up to half a microdollar per grant. Rounding up
  would close that and would cost every buyer up to a microdollar per grant.
- **A cap at the ordinary price.** A bid at or below the index does not
  bound a job's cost by the ordinary call's (How it runs, For agents).
  Charging the lesser of the round's price and the ordinary price for the
  model that ran would make that bound real. It needs a rule for who
  absorbs the difference.
- **Who may authorize a new recipient of the sealing key.** Until that
  takes more than the operator's own release, the claim is that a job
  cannot be read without a public release that does it (Sealed batches).
