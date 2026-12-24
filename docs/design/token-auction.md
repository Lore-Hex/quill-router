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
buyer names a capability grade, not a model or a provider. Work runs in
confidential compute by default, or in a separate open book when the buyer
chooses `"open"`.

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
  `efficient`). Each index refresh writes the day's members of every grade to
  `src/trusted_router/data/grade_members.json`, most-traded first. A provider
  may offer any member of a grade (with a confidential route, for a plain
  grade); each alias, and an order that misses its deadline, routes to the
  grade's four most-traded members. When none of those four has a confidential
  route, the alias also gets the grade's most-traded member that does, so a
  plain order's deadline fallback still has one. The grades change daily: a
  live offer whose model has left its grade gets no work, and the portal says
  so, until the model returns or the offer is withdrawn.
- **Provider accounts and payouts**: the provider portal, earnings balances and
  the payout rail.

What is new is the part that decides who runs where, when, and at what price.

## What trades

| Term | Rule |
| --- | --- |
| Instrument | Work on one capability grade. Plain grades (`advanced`, `professional`, `efficient`) run in confidential compute only. Open grades (`advanced-open`, `professional-open`, `efficient-open`) share the same index and model list, and accept any provider of a listed model. Frontier joins when one of its members can be served. |
| Deliverable | Any model on the grade's published, dated list. The grade is a floor (quality, context length, output length, features), not a model. An order that needs more than the floor is refused at entry, so every offer in a grade can serve every order in it. |
| Quantity | Requests. One request occupies one slot of a provider's capacity until it finishes. |
| Unit of charge | The weighted token: a cached input token counts 1, an uncached input token 10, an output token 40. |
| Price | Microdollars per billion weighted tokens. Quoted to people as a percentage of the grade index. |
| Order type | Limit only, and the limit may be above the index. A bid is good until its deadline, from the next round (one minute) to 31 days out. |
| At the deadline | Work still open runs at the spot price, in confidential compute unless the buyer chose `"open"`, or is canceled if the buyer chose `"cancel"`. |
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

**Provider cooldown.** The first qualifying upstream error pauses new Pool
work for that provider across models and grades for 15 minutes. Pool sends a
Sentry error, and the provider portal shows the pause. Failures during the
same pause do not extend it. At expiry, otherwise eligible offers can receive work again.
Manual pauses, suspensions and withdrawals are not lifted. This changes
neither ordinary routing nor the existing rules for handing back failed work.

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

## Pool Instant

A buyer who does not want to wait for the minute's round can ask for an instant
match. The gateway sends `"instant": true` in `orders/register` with
`lifetime_seconds` 60. After the order is placed and funded, the control plane
runs its solo step (`book.fill_instant`, `clearing.clear_solo`) in the same call.
The step matches the other Instant orders open in the grade too, each in a
solo round of its own (below). If the order is still `pending_new`, nothing
special runs. If the solo step
fails, the desk logs one sanitized error line (`auction_desk.instant_failed`)
and returns the open order as it is, so it lives out its lifetime like any
order.

Rules:

- **Solo, together.** Each Instant order trades in a solo round of its own,
  against the live offers of its grade that have free capacity. One step
  matches the caller's order and up to `INSTANT_GROUP_MAX` (256) other
  Instant orders open in the grade, one after another: the highest limit
  first (for a pegged order, its resolved limit), the earlier arrival
  (`sequence`) at the same limit, each against the capacity the ones before
  it left, each at its own limit and above its own floor. The other orders
  are those open in the grade when the step's lock statement starts; one
  that arrives later is left for a later step. A call whose order an earlier
  step already matched finds it ended and returns it, without a step of its
  own. Another Instant order joins only if it
  is open, before its deadline, can be priced (a pegged order needs the index
  level), and fits `max_round_total`; the others are left for their own
  calls. No ordinary order is changed (the floor below reads them). If a
  scheduled round already filled an order in part, its solo round works on
  the remaining open quantity only. Offers are eligible and ranked as in a
  scheduled round: status `live`, free capacity above zero, pegged limits
  resolved against the grade index the same way, cheapest first then earlier
  arrival. The self-match rule and report are the same as in `clear`: if the
  buyer's account also has a live offer with free capacity in the grade, the
  bid sits out and is reported in `self_match_blocked`.
- **Price.** Every fill of a solo round trades at the buyer's own limit price
  (for a pegged order, its limit computed the same way as in a scheduled
  round), not at the dearest offer used. An offer is used only if its limit is
  at or below the buyer's limit. The buyer does not wait with the others, so it
  pays its own limit. A buyer who waits pays the round's one price. The price
  choice lives in `clearing.solo_clearing_price` so it can be changed in one
  place.
- **Floor.** A solo round trades only if the buyer's limit is at least
  `clearing.instant_floor`: `INSTANT_PREMIUM_BPS` (10%) above the higher of the
  cheapest usable offer and the best waiting bid, rounded up. The best waiting
  bid (`book._read_waiting_bids`) is the highest limit among other accounts'
  orders in the grade that are `new` or `partially_filled` with their deadline
  ahead, not Instant orders and not the orders of this step; a pegged order
  counts at its ceiling, the most it can pay. An open Instant order is left
  out because the next solo step in its grade, its own call's or another's,
  matches it, so it does not wait for the minute's round (the Instant orders
  a step leaves out are under "Limits"). Below the
  floor nothing trades and the order ends as when no offer is usable. An order
  at or above the floor outbids, by 10%, every other account's order that the
  read finds waiting in the grade; the read runs after the offers are locked
  and sees what was committed then (the limits below say what it can miss).
  The buyer's own orders do not count. Without a floor, a buyer could raise an
  Instant order's limit a step at a time until it met the cheapest offer, and
  take capacity that waiting buyers would have won, below what they bid. The
  read is one statement, without row locks, so every order of the step is
  held to the same snapshot of the book. It finds the best waiting bid and its
  account and, only when that account placed one of the step's orders (a
  subquery in a CASE branch that runs only then), the best bid of every other
  account. Both parts use the partial index
  `auction_orders_open_by_grade_price`, reading the grade's open orders from
  the highest limit down, past the rows they leave out (Instant orders, the
  step's own, those past their deadline that a round has not expired yet),
  while the offers stay locked.
- **The instant mark.** An order placed with `instant` true is marked
  (`auction_orders.instant`); the floor leaves marked orders out and the step
  finds the others to match through the partial index
  `auction_orders_instant_open`. The column came after the table: a new book
  gets it from the table's definition, and `book.apply_schema` adds it to an
  older book before running the file, in a transaction of its own. Adding a
  column takes an `ACCESS EXCLUSIVE` lock on the table, which stops readers
  too, so that transaction waits at most two seconds for the lock (then fails,
  changing nothing) and commits before the file builds the column's index,
  which then stops writes to the table but not reads, like the file's other
  indexes. Once the column exists, `apply_schema` takes no lock on the table
  that stops its readers. Releases do not run the schema job, so the code can
  be serving before the column exists. Until then (`book._has_instant_column`,
  which asks the catalog until it sees the column, then never again) orders
  are placed unmarked, the floor counts every open order, and each step
  matches only its own order. A replay does not compare the mark.
- **Spot only.** A new Instant order must choose `on_deadline` "spot": the
  desk refuses "cancel" with `RuleError` (422 `pool_rule_refused`, which the
  gateway passes to the buyer as a 400) before anything is placed or held.
  What the solo round does not match runs at once at the ordinary price, and
  is charged at that price for each request that succeeds. With "cancel" a
  miss would run and charge nothing, so a buyer could step a limit up a miss
  at a time and read the floor for free. This takes away the choice not to
  pay on a miss; it does not ensure that a miss is paid for (see the limits
  below). A replay with `"instant": true` of an order placed with "cancel"
  gets no solo round.
- **Order always ends.** When the solo step runs, the Instant order ends in
  its transaction and reads `expired` in the book and API, whether it matched
  whole, matched in part, or left everything unfilled. Ending even a
  whole-matched order as `expired` keeps anything from resting in the book or
  reopening if a grant later fails to deliver or its lease lapses. That
  includes an order that the minute's round matched whole between the hold and
  the solo step: the solo step matches nothing, writes no round, and ends the
  order as `expired`. Because only an Instant order can be `expired` with
  nothing closed (`closed == 0`), the console labels that case `"Filled"`
  while the stored status and API `status` field stay `expired`. When the
  grade is halted, rounds are paused (or the pause switch cannot be read), a
  pegged order has no index level to price against, the order's deadline has
  passed, `max_round_total` is exceeded, or no offer is usable, nothing trades
  and the whole order ends `expired` with the same end state, hold release,
  and `order_expired` event as a deadline expiry in a scheduled round. When
  the solo round leaves the order final, the desk applies its hold release at
  once, whichever step ended it: that is the registering call handling its
  own order. When another transaction expired the order after this call read
  it open (another call's step, which matched it, or a round at its
  deadline), `fill_instant` writes nothing and returns the order as it finds
  it, with `ran` false and `ended_elsewhere`; the desk applies the release of
  a final order all the same. So it does when its own read, right after
  applying the hold, already finds the order ended, and then it calls no
  step. An order whose own call ended without a step (its step failed, say)
  and that another call's step ends later has its release applied by the
  round job's ledger pass, like a replay of an order already final. An order
  not open at `fill_instant`'s first read is locked alone, waiting for no
  other order.
  The cases in which the solo step does not run are under "Limits".
- **Pause and verification.** Before calling `fill_instant`, the desk runs the
  same verification check (`require_verified`) as new-order placement and grant
  claims, so a replay with `"instant": true` cannot trade on an unverified,
  stopped, or missing fence. When refused, the desk logs
  `auction_desk.instant_skipped` with the reason and leaves the order as it is.
  `fill_instant` also checks `auction_fence` at the start of its transaction
  and raises `BookStopped` when the book is stopped or the fence is missing.
  The operator's pause switch (`rounds_paused`) applies to solo rounds as well:
  when rounds are paused or the pause switch cannot be read, the desk logs
  `auction_desk.instant_skipped` (`reason=paused`, or `reason=pause_unreadable`
  with `error_type`) and calls `fill_instant(..., expire_only=True)`, which
  skips matching and ends the order unfilled as `expired`, the same as for a
  halted grade.
- **Minute auction untouched.** A solo round does not read or update
  `auction_grades.last_cleared_at` and is not refused by `once_per_minute`. It
  writes a row in `auction_clears` and a `round_cleared` event only when volume
  trades; when nothing trades, neither is written. A solo round's
  `round_cleared` event carries `"solo": true` in its `detail` JSON, while a
  scheduled round's event omits `"solo"`. A step that matches several orders
  writes one `auction_clears` row and one `round_cleared` event for each that
  traded, each at a timestamp of its own: 1 microsecond apart, unless a
  timestamp is already taken, when that round moves past the others.
- **One statement per kind of row.** A step, like a scheduled round, writes
  each kind of row with one statement whatever the number of orders and
  fills: the grants, their events, the orders' new states, the offers'
  in-flight counts, the round events, the expiries and their releases. The
  rounds take one statement per attempt, and another only for those whose
  timestamp was taken.

**Locks.** A scheduled round locks its grade row `FOR NO KEY UPDATE NOWAIT`. A
solo round reads `auction_grades.halted` without locking the row, and inserting
into `auction_clears` takes only the foreign-key `FOR KEY SHARE` lock, which
does not conflict with `FOR NO KEY UPDATE`. The solo step then locks, in one
statement, its order and the other Instant orders open in the grade in
`order_id` ascending order (`FOR NO KEY UPDATE`), and then the grade's live
rows in `auction_offers` in `offer_id` ascending order (`FOR NO KEY UPDATE`).
That matches a scheduled round's lock order, so a solo round and a scheduled round
wait briefly on shared rows, cannot deadlock, and cannot grant an offer's
capacity twice. At the start of its transaction, `fill_instant` sets a
transaction-local `lock_timeout` of 3 seconds (`INSTANT_LOCK_TIMEOUT_MS`, via
`set_config('lock_timeout', ..., true)`). It does not change `run_round` or
later transactions on the same connection. The limit applies to each lock
wait, not to their sum: a wait for the order row followed by a wait for an
offer row can take up to 3 seconds each. When the timeout fires,
`fill_instant` rolls back and raises `ConflictError`, the desk logs
`auction_desk.instant_failed` with `error_type=ConflictError`, and the order
rests as it was (`new`, or `partially_filled` if a round had matched part of
it).

**Limits.**

- A solo round that trades appears among the rounds in `auction_clears`, so
  tape views (`latest_rounds`, `list_rounds`, `daily_summary`) list and
  aggregate it alongside scheduled rounds.
- Only one solo step runs at a time per grade because each locks the grade's
  live offers and the Instant orders open in it. The calls queued behind it
  usually find their orders already matched by it, and return them.
- The hold and the solo round are two transactions, so the minute's round can
  land between them and fill the order, in part or whole, at the round's
  price. The solo step then works on what is left, and ends the order either
  way.
- The solo step does not run in three cases, and the order then rests for its
  60 seconds like an ordinary order (a round can match it, the step of the
  next Instant order in its grade can match it, and a round expires it at its
  deadline): the step failed (`auction_desk.instant_failed`, for
  example on the lock wait limit); the book stopped being verified between the
  start of the registering call and the solo step
  (`auction_desk.instant_skipped`); or the order is still `pending_new`.
- The pause rule depends on the pause switch. If rounds are stopped without
  writing the switch (the worker removed and the schedule paused by hand),
  Instant orders still run solo rounds and trade while the book stays
  verified, which is up to ten minutes after the last good run. After that new
  orders are refused.
- If a solo round and a scheduled round read the same microsecond, the
  scheduled round fails for that minute (`auction_clears_one_per_round`) and
  runs on the next minute (a solo round colliding with an existing clear
  timestamp steps forward to a free one).
- A halt can return while a solo round that already read the grade commits,
  because a solo round does not lock `auction_grades`.
- Nothing ties `instant` to a lifetime of 60 seconds except the gateway.
- Probing the floor is cheap, and not always paid for. A miss runs the
  unmatched requests at the ordinary price, a batch can be one request, and a
  fallback request that fails (for example because the buyer cannot pay the
  ordinary price) is not charged. A miss also has other causes (no free
  capacity, the self-match rule, a halt). A probe that rules those out learns
  10% over the higher of the cheapest offer and the best waiting bid, not the
  bid itself.
- The floor counts orders as its read sees them. An order whose hold is
  confirmed, or whose work comes back to the book, after the read is not
  counted, and the solo round can take capacity that order would have won in
  the next scheduled round.
- A scheduled round chooses the orders it will match by its own clock,
  before it locks the offers. An order whose deadline falls between that
  moment and a solo round's read can still be matched by that round, if
  capacity is left, but does not count toward the solo round's floor, so the
  solo round can take the capacity first at a lower price.
- Until the schema job adds the instant column, Instant orders count as
  waiting bids for one another, and each step matches only its own order:
  under load the first of two Instant orders racing in a grade counts the
  second, which is still open, and misses unless its limit clears 10% over
  the second's. Orders placed before the column
  existed stay unmarked.
- A step matches at most `INSTANT_GROUP_MAX` other Instant orders, those with
  the lowest `order_id`; the rest wait for the next step. Price priority holds
  within a step's group only: an order left out by the cap can find the
  capacity taken by lower limits inside it.
- An Instant order that a step leaves out (past its deadline, a pegged order
  with no index level, or larger than `max_round_total`) waits for its own
  call. It does not count toward the floor either.
- A pegged order counts at its ceiling, which can be above the limit its peg
  resolves to in a round, and it counts even when there is no index level to
  price it, when it cannot trade at all. Either way the floor is higher, not
  lower, than the bid the order could make.
- Replay comparison does not check the instant mark. Replaying an ordinary
  resting order (registered without `instant`) with `"instant": true` runs a
  solo step for it and ends it, unless the order chose "cancel"; the order
  stays unmarked, so no other step takes it up. The gateway never sends that
  because a batch's instant flag is fixed when it is created.

**Scale.** A scheduled round's cost grows with the orders it reads and the
fills it writes, but not by a database round trip per fill: each kind of row
is written with one statement. Pool Instant's ceiling is one solo step at a
time per grade, since each step locks the grade's offers. A step matches the
Instant orders open in its grade when its lock statement starts, up to
`INSTANT_GROUP_MAX` others, and a call whose order an earlier step matched
returns without a step of its own. So under load there can be fewer steps than
orders: a step whose group still holds several open orders when it gets its
locks matches them all and shares its cost among them. (Calls that start one
just after another can still each find only their own order open, when each
step's predecessors ended the others.) Each call still takes a database
connection while it waits for its step, so the connection pool bounds how many
wait at once, and the one floor read holds every order of a step to the same
snapshot. Beyond that, the path is a matcher process per grade that holds the
grade's open book and offers in memory, matches as orders arrive, and writes
each batch of results to PostgreSQL as its journal, with the same tables and
the same reads.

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
- The hold does not pass through a request's reservation. A key's spend
  limits see it only through the key hold below (`TR_AUCTION_KEY_BUDGETS`,
  on by default); with that setting off, an order from a key with a limit is
  refused.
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

### Orders from keys with spend limits

With `TR_AUCTION_KEY_BUDGETS` on, the book names a keyed order's hold
instruction `key-hold:<order_id>` (`book.key_hold_idempotency_key`) instead of
`hold:<order_id>`, and its release `key-release:<order_id>`: the book names a
release after the order's hold row, never after live settings. The names are
part of the immutable instructions, so the worker decides from them whether
the order touches the key. A worker that predates key holds refuses both
names and leaves them pending, so it can never return the money without
closing the key side. The exchange database refuses a `release:<order_id>`
for an order held as `key-hold:` (trigger
`auction_ledger_outbox_release_names_its_hold`), so a book that predates key
holds fails to cancel or expire a keyed order rather than write a release a
predating worker would apply without the key side. Releases do not run the
schema job, so while that trigger is not installed and firing for ordinary
sessions (checked in each keyed order's transaction, holding the outbox
lock the hold's insert takes, so no trigger change commits in between), a
book with the
setting on holds every order against the workspace only and logs
`auction_book.key_holds_waiting_for_schema`, and the control plane refuses
keys with limits as if the setting were off (`AuctionBook.key_holds_ready`).
Registration also tells the book that the key has limits, so if the trigger
stopped firing after that check, the book rolls the placement back
(`KeyHoldUnavailable`, the same 403 `pool_key_capped`) rather than hold the
order against the workspace only. The trigger must stay enabled while keyed
orders are open.
The setting is on by default. It was turned on one release after the names
shipped, once every process that runs the book or applies ledger
instructions (each control plane instance as well as the worker) knew them,
and every key reshard ran from that version or later: an older reshard does
not wait for open Pool orders and could spread one's usage off the shard its
close returns it to. Before rolling back below the version that shipped the
names, turn the setting off (`TR_AUCTION_KEY_BUDGETS=false`) and wait until
no keyed order is open and every keyed release is applied.

- **Hold.** The guarded hold debit takes the workspace's money and then, in
  the same transaction and after the credit row (every transaction that
  writes both takes the credit row first), books the whole hold as the key's
  usage (`pool_budget.reserve`): into its lifetime counter and into the
  daily, weekly and monthly windows current then, on the key's one counter
  shard. A key with limits on several counter shards is not held
  (`pool_budget.holdable`; registration answers 403 `pool_key_capped`), nor
  one whose shard count is not a plain integer: on several shards, a
  lifetime limit set or cut while requests are open can leave one shard's
  share larger than the room the key as a whole has, for ordinary requests
  too, and an order open far longer than a request would widen that gap
  (even a key with window limits only may get a lifetime limit while its
  order is open). Keys have one shard unless an operator split one for
  heavy traffic. Usage, not
  `reserved`: `reserved` must keep equalling the open request holds in
  `tr_reservation`, which the counter auditor, its repair and the reshard
  check sum. A key without any limit is not touched; alert-only windows are
  booked but never refuse. The order is refused when the whole key's
  lifetime limit or an enforced window (a strict-budget key's outstanding
  request holds included) cannot take it, or when the key is gone, disabled,
  expired, or no longer the workspace's: the debit rolls back and the
  refusal is remembered as for a short balance, so the order is rejected and
  nothing moves. The hold marker remembers each shard's part and the start
  of each window it was booked to.
- **Release.** The release credit keeps the order's usual event id
  (`auction:<identity>:release:<order id>`, whichever name its instruction
  has), so it fits the ledger's columns and a release a predating book
  named `release:` is still the same credit. After it (also for a release of
  zero), the worker closes the key side once (`settle_pool_key`): it reads
  the counter shards the order was booked to and takes the unused part back
  off them and no others, as an ordinary request's unused hold comes off its
  shard when it settles, off its lifetime counter and its windows alike (a
  marker naming several shards gives back first on those furthest over
  their share). After a limit set or cut while the order was open, the key
  is left with exactly the room its new limit leaves, as after an ordinary
  request. The key keeps its one shard while the order is open: Spanner
  counts the open Pool orders of each key (`pool_key_open`, written in the
  hold's and the close's transactions), and no reshard runs while any are
  open (checked again in the reshard's transaction), neither one that
  spreads usage over the shards anew nor one that only adds shards
  (`preserve_open_holds`).
  Spanner keeps a deleted key's rows for settlements in flight, so there the
  refund still reaches them. Off each window it comes back only while its
  shard's window still starts where the order was booked; a later period
  never gets credit for it, and no window start moves back. Once the period
  has ended on that shard (a faster clock rolled it), the order's usage for
  it went with it, and nothing comes back. A counter that counts less than
  the order booked to it was changed by something else (a repair): nothing
  comes off it, since what is left may be what the order did spend, and it
  is logged (`pool_budget.counter_below_booking`). The check compares one
  order's booking with the whole counter, so other open orders' usage on the
  same counter can hide a repair that lowered it; nothing in normal operation
  lowers usage, so it needs earlier damage. What no shard can take is
  logged (`pool_budget.refund_short`) and
  the key keeps it as usage. A close that fails leaves the release
  instruction pending, and the next pass repeats it; the release credit is
  once-only. A marker that does not add up (its parts must sum to the
  booked amount, on shards the key had, each window start a period
  boundary the order could have been booked to) is an error naming the
  hold's event id: no retry mends it. The hold refuses an order rather than
  book it into a period the release would not recognise (a start that is
  not a boundary, or more than an hour ahead of this server's clock).
- **Budget alerts.** After an accepted hold the worker runs the key's
  budget-alert check, as a settle does for an ordinary request, so Pool
  usage that crosses an alert-only window emails the owner. A retried hold
  that finds itself already held runs it again (the first answer may have
  been lost before the check ran). The check marks each window it has told
  of, so a retry after the first check sends nothing more; two checks at
  the same moment may both send, as for ordinary settles. Postgres does
  not read typed counters yet, so it sends none, for ordinary requests
  either.
- **Registration.** The control plane admits keys with limits. Registering
  applies the hold at once, and the hold decides. When it was refused and the
  key's enforced limits explain the refusal when the control plane looks
  again (reading the key's limits and usage as they are then), the buyer gets the key-limit answer instead of a short balance: 403
  `key_limit_exceeded` for the lifetime limit (the gateway does not pass a
  402 through), 429 `key_window_limit_exceeded` with `Retry-After` for a
  window. The order stays rejected either way and nothing moved: the
  rejection lasts, while its explanation is worked out again on each call,
  so a replay after a window has reset may get the rejected order instead
  of the 429. Racing calls cannot turn an accepted order into a refusal. The explanation is best effort: if the key's usage cannot
  be read, the rejected order is the answer. Postgres does not read typed counters yet, so there a
  refused order comes back rejected without the key-limit answer.

A key's usage therefore shows an open order at its full hold until the order
ends, like the workspace's balance.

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
puts the book behind the ledger, and no identifier repairs that: "A
database put back to an earlier moment", below, says what stops it. A
copy of a database that already holds the row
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

`schema.sql`, the book's nine tables (the gateway routes have five more,
described in the file):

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
| `auction_fence` | One row: the mark that only grows, when a run last verified the book, and the stop. Triggers refuse removing the row and lowering the mark. |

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

### A database put back to an earlier moment

A failover to the standby of the regional pair is not a restore: it loses
nothing that was committed. A restore is one: the book goes back and the
credit ledger does not. The ledger then holds events the book no longer
knows, and it answers each event id once, so after a restore an event id
repeats safely only for an instruction that was already applied at the
restored moment. A restored book that simply carried on would go wrong
without a trace, because every ledger call is answered and every row is
marked applied:

- The release of an order that was not final at the restored moment has
  the event id of the release the lost history may already have applied.
  The ledger keeps the first: a second release moves nothing, whatever its
  amount. If the restored order ends up charged less than in the lost
  history, the buyer gets back less than the restored book says. If it is
  charged again, its providers are paid for work no hold covers, and the
  platform bears that, for one order at most its hold. A test pins this
  case.
- The charge of a grant that existed at the restored moment and was settled
  in the lost history has that settlement's event id, so a second
  settlement pays its provider nothing, whatever it reports. A grant made
  after the restore has an id of its own and is paid.
- An order placed in the lost interval has no row any more, so its hold
  stays debited until someone returns it by hand.

In every case a buyer is debited one hold for an order and no more.

**The fence** (`fence.py`) stops such a book. The book keeps a mark that
only grows, and the credit store keeps a copy of it under the book's
identity, for ever. Every run begins by comparing the two:

1. It reads the copy. (Beside it the credit store keeps the operator's pause
   of the rounds, which it reads first. If that is set, the run ends here,
   without a look at the book.)
2. If the copy is above the book's mark, the book has lost history: the run
   records a stop in the book and does nothing else. Otherwise it raises the
   book's mark by one.
3. It writes the raised mark to the copy.
4. It records in the book that the book is verified. If the mark it raised in
   step 2 is no longer there, the book was put back meanwhile: it records a
   stop instead.

Only then do the rounds, the sweep and the drain run. That is two reads and
one write of the credit store for each run, all by complete primary key,
and no request outside Pool is touched.

The book's mark is raised before the copy is written, and the copy is read
before the book's mark is. So the copy read is always a mark the book has
already held, and nothing but lost history can put it ahead:

- A copy that cannot be read or written: that run does nothing more and
  fails, and the next one starts over. A market that cannot be checked does
  not trade.
- Two runs at once each raise the mark under the row's lock.
- A failover keeps every committed mark.
- A first run finds no copy, which is not ahead of anything.
- A database created anew has an identity of its own, so it is a first run
  too. (The holds of the book it replaces stay debited. The fence says
  nothing about those.)

A stopped book refuses every change that could move work or money: orders
and cancels, offers placed, turned on or changed, rounds, claims, renewals,
settlements, and every ledger instruction. It can still be read, its grades
can be halted and resumed, and its offers can be paused, suspended and
withdrawn. It stays stopped until an operator has reconciled it with the
ledger and cleared the stop by command. The [runbook](../runbook.md#pool) has
the steps.

A stop only comes with a run, and whoever restores the database has usually
paused the rounds. So two things also need a recent verification: an order is registered, and work is claimed, only if a run
verified the book in the last ten minutes. A book put back by more than
that has no such verification. The cost is that ten minutes without a run,
whatever the cause, close Pool to new orders and new claims. Work
already claimed can still be renewed and settled, and orders canceled, but
the money waits: the ledger instructions stay in the book until a run has
verified it.

What the fence cannot see is history lost since the last mark that reached
the credit store: about a minute while the rounds run, and while they are
paused, everything since the pause. For that the operator has a command
that stops the book and puts the copy ahead of the book's mark, so that
whatever moment the book is put back to, the next run finds it behind. The
runbook runs it before and after every restore. A run looks only at its
start, so a restore that finished while one was under way would be seen by
the next one.

## The order book

`book.py` is the only code that writes the market's tables; the fence's row is
written by `fence.py`. Each public method of `book.py` is one transaction. It
decides nothing itself: who trades, at what price, what an order's state
becomes and what a grant costs all come from `clearing.py`, `lifecycle.py`
and `pricing.py`. The book reads rows, calls the rules, and writes what they
say.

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
it is refused if the clock has not passed the grade's last round. The minute's
rounds are refused as well when that reading lies in the same UTC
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
  with the lookup hash of the API key that placed it: the control plane
  finds the key by it, and the order keeps that key's own hash (the one
  usage records carry) for the buyer's usage record and for a
  cancellation ("orders/cancel" below). No matching rule reads it.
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
- **Round.** Once a minute a run, for each grade, locks the grade row
  (`FOR NO KEY UPDATE NOWAIT`: it does not hold up new orders, and a second
  round that finds the row locked fails at once instead of waiting), reads
  the book, resolves pegs against the index, calls `clear`, and writes the
  round, its grants and its events in one transaction.
- **One round per grade per calendar minute.** The book decides it, under
  the grade lock, from the database clock: a round asked for in the same
  UTC calendar minute as the grade's last round is refused and writes
  nothing. Two rounds a few seconds apart on either side of a minute
  boundary both clear; two rounds forty seconds apart inside one minute do
  not. The rule is a keyword of `run_round` (`once_per_minute`) that every
  run passes; a round driven by a test without it has no time rule. There is
  no interval setting.
- **What runs the rounds.** One process that is always up, the rounds worker
  (`round_worker.py`), makes a run at the start of every minute. It opens
  the credit store and the exchange's connections once, so nothing but the
  round itself comes between the minute and its prices: starting a job each
  minute took longer than the minute. It starts a run half a second after
  the minute, because the database's clock decides which minute a round is
  in, and a run that is early by that clock would be refused. A new process
  starts a quarter of a second sooner until it has held a round itself,
  because during a release it has to hold one, while the old process still
  runs, before it may take the old one's place. A run that
  took longer than its minute is followed at once by one for the minute it
  ended in; the minutes between have no round. A failed run is logged and
  the loop goes on. The process ends, for the platform to start another, when
  five runs in a row have failed (with no grade's round held) or one has not
  ended after 150 seconds.
- **The round job** (`tick_cli.py`) makes one run and ends. It is the tool
  for a run by hand, and a schedule, normally paused, can start it every
  minute in the worker's place. A job that starts in the last five seconds
  of a minute waits for the boundary; any other start runs at once, for the
  minute it finds itself in. The worker and any number of jobs can run at
  the same time, because of the two rules above and because the credit
  ledger answers each event id once.
- **Pausing the rounds.** One command sets a switch in the credit store, and
  every run reads it before it does anything, whatever started it. It is
  data, so no release and no restart undoes it, and it is not in the
  exchange database, so a restore does not either.
- **Off, misconfigured, failed.** With `TR_AUCTION_ENABLED` false the worker
  stays up and does nothing, the round job logs that it is disabled and exits
  0 without a heartbeat, and the schema job, which is run by hand, exits 1
  having done nothing; none of them connects to anything. Enabled with no exchange database named is a
  configuration error, not "off": all three exit 1 and the settings refuse
  to load. The round job exits 1 without a heartbeat when every part of
  the tick failed, and 0 otherwise, with a heartbeat if one could be
  written; any failure is logged at ERROR with the report. The heartbeat
  step comes before the job tries any unsent overload pause emails, and the
  email step never changes the exit status or heartbeat (see
  grants/overload). Its report line and the schema job's line carry the
  book's identity, so that a log shows which database a job acted on.
  A heartbeat that cannot be written is logged and does not change the
  exit code: the missing heartbeat is the signal. Every run begins with the
  fence ("A database put back to an earlier moment"). When the book is
  stopped, or cannot be verified, which includes a credit store that cannot
  be opened, no round, sweep or drain runs and the job exits 1 without a
  heartbeat. While the rounds are paused none runs either, and there is no
  heartbeat, but that is no failure: the job exits 0. The worker's runs do
  the same as the job's in all of this, except that the process goes on.
- **What the logs can carry.** The exchange's own code never logs or
  reports exception text. Its lines carry fixed event names, fixed reason
  codes, an exception's type name and a code location. A failed connection
  attempt and a failed check of a connection at checkout are replaced by
  a fixed error (fixed text and the original type name) before the
  connection pool logs them, and a run logs a heartbeat it could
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
  exchange database. So the rounds worker, the round job and the schema step
  have to run as the control surface's account, and the public service
  cannot read the tape from the exchange database. The NYTE Pool page reads
  the anonymous, cached `GET /v1/pool/prices?book=advanced` on the control
  surface. No database access is granted to the static site or public service.
  The 24-hour view excludes Instant and uses each round's recorded index;
  no match means no price, and no index means no comparison.

## The gateway contract

The gateway and the control plane meet in eight internal routes. This
section is the contract between the two. The control plane's side is
`routes/internal/auction.py` over `token_auction/gateway_desk.py`,
`overload.py` and `usage.py`; where this section says what the gateway does,
that code lives in the gateway's repository and is not checked here.

### What the buyer sends

`POST /api/beta/batches` on the gateway, as for any batch, with two
differences. `model` is a grade: `advanced`, `professional` or `efficient`,
with or without the `trustedrouter/` prefix (Frontier is not traded). And
the body carries a `pool` block:

    "pool": {
      "max_price": "85%",            percent of the grade's index; may be above 100%
      "finish_within": "4h",         60 seconds to 31 days: Ns, Nm, Nh, Nd
      "on_deadline": "spot",         "spot" (default) or "cancel"
      "min_privacy": "confidential"  "confidential" (default) or "open"
    }

The gateway turns `max_price` into whole basis points of the index
(`limit_bps`) and `finish_within` into whole seconds (`lifetime_seconds`).
It refuses more than 28 days itself while its batch bucket deletes objects
after 30. A pool batch is text only and has at most 50,000 requests.
With `"confidential"` (the default), the gateway registers the order under the
plain grade (`advanced`, `professional`, or `efficient`), where only
confidential providers may offer, and runs any post-deadline work on
confidential providers only. With `"open"`, the gateway registers the order
under `<grade>-open` (`advanced-open`, `professional-open`, or
`efficient-open`), where any provider of a listed model may compete in a
separate book with its own price, and post-deadline work may use any provider
of the alias with no confidentiality promise. Thinking and reasoning settings
are refused on `"open"` batches.

Every request has a bound, which the gateway works out before it registers
the order and without knowing which model will run the request:
`input_tokens`, the number of bytes of the stored request body, which is at
or above its token count for ordinary text; and `max_output_tokens`, the
request's own cap, or 4096 when it names none. The bound is what the buyer's
money is held for, so a hold is usually several times the charge and the
difference comes back when the order is final. The gateway sends the output
cap to the provider as a hard limit and never reports more than a request's
bound when it settles.

### Rules for all eight routes

- `POST` with a JSON body under `/internal/gateway/auction/`, with the
  internal gateway credential that every `/internal/gateway/` route takes.
- Three checks run in this order before a route does anything else. The
  credential: a wrong or missing one is 401 `unauthorized`. The switch: with
  Pool off (`TR_AUCTION_ENABLED` false) every route answers 503
  `pool_unavailable`, whatever the body holds, and reads nothing. The body:
  it is strict, so an unknown field, a value of the wrong type (no coercion)
  or a value outside the range given below is 400 `bad_request`. (A body
  that is not JSON at all is refused with the same 400 before the other two
  checks.)
- With Pool on, a route answers 503 `pool_unavailable` when the exchange
  database or its connection cannot be reached, when the exchange database has
  no identity row, or when the key store or credit store is unavailable or hits
  a write conflict (except on orders/register once an order is or may be
  placed, which follows the unknown-outcome rule below and answers 503
  `service_unavailable`). That answer and the one for Pool being off are
  retryable.
- The fence ("A database put back to an earlier moment") gives the same
  503 `pool_unavailable`. While the book is stopped: on orders/register,
  orders/cancel of an order that has not ended, grants/claim, grants/renew
  and grants/settle. When no round has verified the book in the last ten
  minutes: on orders/register and grants/claim. The exception is a repeated
  registration of an order that is in the book: it never gets that answer,
  because the order rests (a stopped book answers 503
  `service_unavailable`). orders/status, orders/ready and grants/overload
  answer as usual.
- A success is `{"data": {...}}`. An error is the usual error object, and
  every error these routes answer on purpose carries a non-empty `type`. The
  gateway reads a 404 without a type as "this route is not deployed".
- What the order book refuses keeps one mapping across the routes: a conflict
  is 409 `conflict`, a broken rule is 422 `pool_rule_refused`, and something
  that does not exist is 404, with `order_not_found` on orders/status and
  orders/cancel, and `not_found` on every other route (orders/register and
  the grants routes). On orders/status and orders/cancel, 404
  `order_not_found` is answered when, and only when, the route has read the
  book and it holds no such order of the caller's: for orders/status none
  with that id for the key's workspace, for orders/cancel none with that id
  that this very key placed. Every other failure keeps its own answer and is
  never `order_not_found` (a deleted or unknown key is 404
  `invalid_api_key`, and the switch being off or the book being unreadable is
  503 `pool_unavailable`). An order that is not the caller's in this sense,
  and a grant that another gateway holds or
  that nobody has claimed, answer exactly like one that does not exist
  (grants/renew is the one exception, below).
- Money is whole microdollars. A price is microdollars per billion weighted
  tokens (a cached input token weighs 1, an uncached input token 10, an
  output token 40). Times are RFC 3339 in UTC, ending in `Z`.
- Identifiers and byte bounds: in the body, `order_id`, `batch_id`,
  `after_order_id`, `grant_id` and `gateway_id` are 1 to 255 characters and
  at most 255 UTF-8 bytes (`MAX_IDENTIFIER_BYTES`), `grade` is 1 to 64
  characters and at most 255 UTF-8 bytes, and `api_key_lookup_hash` is 1 to
  128 characters and at most 128 UTF-8 bytes; each must be valid UTF-8 with
  no NUL characters. Anything outside is 400 `bad_request` on every route,
  before anything is read. The order book enforces two tighter UTF-8 byte
  limits on registration (422 `pool_rule_refused` beyond): 128 UTF-8 bytes
  for a new order's `order_id` (`MAX_ORDER_ID_BYTES`) and 128 UTF-8 bytes for
  the stored `api_key_hash` (`MAX_API_KEY_HASH_BYTES`). On orders/cancel and
  orders/status, an `order_id` above 128 UTF-8 bytes (up to 255 UTF-8 bytes)
  answers 404 `order_not_found`, since no such order can exist.
- The gateway sends one fixed `gateway_id` for each order, `pool:<batch id>`,
  from whichever of its instances holds the batch's job, so that a retry or a
  takeover after a crash is the same holder. An `order_id` is the gateway's
  own identifier (derived from the batch id so a retried registration replays)
  and is used once for ever: the control plane refuses nothing extra for an
  unused id, and a second registration of a used id with another body is the
  409 conflict below (or 404 `not_found` if it belongs to another workspace).

### orders/register

Request:

    order_id              1 to 255 characters and at most 255 UTF-8 bytes (400 beyond); above 128 UTF-8 bytes (MAX_ORDER_ID_BYTES) is 422; chosen by the gateway and used once for ever
    batch_id              1 to 255 characters and at most 255 UTF-8 bytes (400 beyond); one order for each batch
    api_key_lookup_hash   the buyer's key, 1 to 128 characters and at most 128 UTF-8 bytes (400 beyond); resolved key hash at most 128 UTF-8 bytes (MAX_API_KEY_HASH_BYTES, 422 beyond)
    grade                 a traded grade, 1 to 64 characters and at most 255 UTF-8 bytes (400 beyond); any non-traded grade is 422
    limit_bps             1 to 1,000,000 (400 beyond): the ceiling, in basis points of the grade's index
    lifetime_seconds      60 to 2,678,400 (400 beyond)
    on_deadline           "spot" or "cancel" (400 otherwise)
    requests              1 to 50,000 pairs [input_tokens, max_output_tokens], each number 0 to 10^15 (400 beyond)
    instant               optional boolean, default false (400 if not a boolean); when true, runs one solo round immediately after funding (see Pool Instant)

The control plane checks the key, in this order, and stops at the first
refusal:

| What it finds | Answer |
|---|---|
| no such key | 404 `invalid_api_key` |
| `TR_AUCTION_ALLOWED_WORKSPACES` is set and the key's workspace is not in it | 503 `pool_unavailable`, the same answer as Pool being off |
| the key is disabled or expired | 404 `invalid_api_key` |
| the key lacks the `inference` scope | 403 `insufficient_scope` |
| the key belongs to another plane, or to a registered app | 403 `forbidden` |
| the key has a spend cap of any kind, and `TR_AUCTION_KEY_BUDGETS` is off (or the exchange database lacks the trigger key holds need), or the key's usage is on several counter shards | 403 `pool_key_capped` |
| the workspace is missing, or its home is another plane | 403 `forbidden` |
| the workspace's billing is paused | 403 `forbidden` after abuse, otherwise 503 `service_unavailable` with `Retry-After` |

`TR_AUCTION_ALLOWED_WORKSPACES` is a list of workspace ids separated by
commas, for a first test with a few buyers; empty, which is the default,
admits every workspace. Nothing is read from the exchange database before
that check.

Then the control plane reads the grade's index (none that is fresh: 503
`pool_index_unavailable`, retryable), sets the order's ceiling price to
`limit_bps` of it (a ceiling above the largest price is 422), sizes the hold
as the sum of every request's worst case at the ceiling (all input counted
as uncached, output at its cap; more than an order may carry is 422),
places the order, and takes the hold from the workspace's balance (and, with
`TR_AUCTION_KEY_BUDGETS` on, the key's limits) before it answers. When the
hold was refused and the key's limits explain it, the answer is 403
`key_limit_exceeded`, or 429 `key_window_limit_exceeded` with `Retry-After`,
instead of the rejected order ("Orders from keys with spend limits").

Response `data`:

    order_id, workspace_id, status, ceiling_price, hold_microdollars,
    expires_at, created

`status` is `new` when the hold was taken (or `expired` after a
solo round when `instant` is true), `rejected` when the balance (or
the key's limits, when they do not explain it as above) did not cover it, and `pending_new` only when the hold could not be decided
before the answer or the order could not be read again afterwards; the
gateway then asks orders/status, and the minute job decides any pending hold.
A `pending_new` answer says that acceptance is not confirmed by this answer:
the hold may already be taken. `created` is true for
at most one call that was answered, also when two identical registrations
race; after an unanswered registration the replay may be the one that sees
it, and every later call answers `created` false. `workspace_id` is the
buyer's workspace, which the gateway uses to scope the provider's prompt
cache as it does for an ordinary request.

Replay: an `order_id` that already belongs to another workspace answers 404
`not_found` exactly like an unknown order, whatever the body holds (including
a request list that would overflow the hold at the other order's ceiling), and
takes no hold. For the caller's own order, the same `order_id` with the same
body returns the same order, with `created` false (true for at most one
answered call, including across concurrent races; after an unanswered
registration the replay may be the one that sees `created` true) and whatever
status the order has by then. A replayed body is sized at the ceiling the
order was placed with, so an index that has moved does not turn a replay into
a conflict, and it is answered even when the index has gone stale meanwhile. A
body that differs in grade, batch, key, `limit_bps`, `lifetime_seconds`,
`on_deadline`, the number of requests or the hold they add up to (including a
request list whose hold or weighted total overflows at the stored ceiling) is
409 `conflict`, and so is a second order for the same batch. Two request lists
of the same length and the same hold are not told apart.

No final refusal once an order may rest in the book: the gateway treats a
typed refusal of orders/register as final for the buyer and forgets the
batch: 400, 403, a 404 with a type, 409 and 422 with a type, 429 with a
type, 503 `pool_unavailable`, 503 `pool_index_unavailable`, and an answer
with `status: "rejected"`. So a call that has placed the caller's order, or
found it already resting, never gives one of those answers for a failure:
once the order is placed, or may be placed, any failure afterwards answers
either the order itself (with status
`pending_new` when the hold could not be decided or the order could not be
read again after the hold step) or 503 `service_unavailable` (or a 500),
never a final refusal above. The gateway treats 503 `service_unavailable`, a
500, an error without a type, a timeout or a transport failure as an unknown
outcome: it keeps the batch, resolves it by replaying orders/register with
the same `order_id` and body or by asking orders/status or orders/cancel,
and never tells the buyer "refused" while the outcome is unknown. `created`
is true for at most one call that was answered: after an unanswered
registration the replay may be the one that sees it. Two typed answers can
still be given while an order of the caller rests: the 409 for a replay
whose body differs from the stored order (the replay rule above), and a
refusal given before the book was read, because a replay cannot be told
from a first call until then (the key was disabled or capped in between,
the switch was turned off, the exchange database or the key store could not
be reached). That is why the gateway resolves an unknown outcome as follows.

Resolving an unknown outcome (the gateway's side): once a registration has
had an unknown outcome, only an answer that speaks about that order ends the
resolution: the order from a replayed orders/register, an answer of
orders/status or orders/cancel, or 404 `order_not_found` from one of those
two. No other answer ends it: not 503 `pool_unavailable` or
`pool_index_unavailable`, not 403, not a 404 of another type (such as
`invalid_api_key` or `not_found`), and not 429. The gateway keeps its record
and tries again until one of those arrives or until the order's
`lifetime_seconds` plus a margin has passed since the first attempt. It
always asks with the key of the registration: another key of the workspace
can read the order's status, but orders/cancel answers it 404
`order_not_found` although the order rests. If the buyer was told the
creation failed, the gateway cancels the order when it finds it; if the
buyer was given the batch, it carries on with the order.

Two limits of this version: an order whose key was deleted, and an order
that rests while the switch is off (`TR_AUCTION_ENABLED` false), cannot be
looked up or canceled through orders/status or orders/cancel (the routes
answer 404 `invalid_api_key` and 503 `pool_unavailable`, never
`order_not_found`). In either case the gateway keeps its record, and the
order's hold is returned when the order expires in the book, which needs the
round job to run.

### orders/cancel

Request: `order_id`, `api_key_lookup_hash`. Response: `order_id`, `status`.

An order is canceled only for the API key that placed it, and the gateway
always names the key of the batch's owner. A key that does not exist (or was
deleted) is 404 `invalid_api_key`, and a key that was disabled, expired or
narrowed after it placed the order can still cancel it. The route answers
404 `order_not_found` when, and only when, it has read the book and it holds
no order with that id that this key placed (whether no such order exists, it
belongs to another workspace, or another key of the same workspace placed
it, with the same wording apart from the order id). Nothing changes then. The
gateway relies on this when it ends the order of a sealed batch whose sealing
key is lost: it can no longer verify who owned that batch. Every other failure
keeps its own answer and is never
`order_not_found`: a deleted or unknown key is 404 `invalid_api_key`, the
switch off or the book or key store unreadable is 503 `pool_unavailable`,
and a rule or conflict refusal of the book keeps 422 `pool_rule_refused` or
409 `conflict`. An order that is already canceled, expired, rejected or
complete answers its status again, so a cancel can be repeated. Work already
granted and claimed finishes or lapses as it would have. When the cancel
makes the order final, what is left of its hold goes back to the balance
before the answer; if that step fails the cancel still stands and the minute
job returns the money.

### orders/status

Request: `order_id`, `api_key_lookup_hash`, with the same error rules as
orders/cancel, but here the key only says which workspace is asking, and
every key of the workspace will do: the route answers 404 `order_not_found`
when, and only when, it has read the book and it holds no order with that id
for that workspace (no such order or another workspace's order, with the
same wording apart from the order id), and every other failure keeps its own
answer and is never `order_not_found` (a deleted or unknown key: 404
`invalid_api_key`; the switch off or the book or key store unreadable: 503
`pool_unavailable`). Response:

    order_id, workspace_id, status, quantity, filled_quantity, open_quantity,
    hold_microdollars, charged_microdollars, expires_at, on_deadline

`status` is one of `pending_new`, `new`, `partially_filled`, `filled`,
`canceled`, `expired`, `rejected`. `filled_quantity` counts the requests
delivered. `open_quantity` counts the requests that are neither delivered
nor out under a grant: `quantity` minus the delivered ones minus the ones a
grant holds now. While the order works they rest in the book; once it has
ended they are what was left undone, and for a rejected order that is all of
them. For an order that has ended with `on_deadline` "spot",
`open_quantity` is the work left for the ordinary price.

Grants of an order that has ended. No grant is created once an order is
`canceled`, `expired` or `rejected`. `filled` is not final in that sense:
a grant that lapses, or is settled for fewer requests than it held,
returns its work to open, the status goes back to `partially_filled`, and
a later round before the deadline can grant it again. After orders/status
says `expired` or `canceled`, a grant of that order can still be claimed
(an offered grant stays claimable until the lapse job ages it out, 180
seconds by default), renewed and settled with a charge, and orders/ready
still lists the order. `open_quantity` never includes work out under a
grant: `quantity` minus `filled_quantity` minus `open_quantity` is the work
still under a grant, and an order is finished only when that is zero.

So the gateway never treats an order as finished, and never starts the
spot fallback for it, on the status word alone. A buyer is charged once
for a request by three fences, none of them a clock: before any spot
request the worker reads storage again and skips a request whose result
exists; a granted run whose create-only write of the result is refused
leaves that request out of what the grant is settled for; and the
arithmetic above says when nothing is out under a grant. What remains is
two runs of one request in flight at the same time, which needs a stale
gateway instance that is still running. Refusing a claim once the order
has ended is not part of this version: it would not close that case, and
it would hold provider capacity until the grants age out.

### orders/ready

Request: `limit` (1 to 500, 400 beyond) and optionally `after_order_id` (1 to
255 characters and at most 255 UTF-8 bytes, 400 beyond). Response:
`orders`, a list of `order_id`, `batch_id`, `grade`, `offered_grants`,
`offered_quantity`, ordered by `order_id`. It is a snapshot: an entry's
grants may be gone by the time the gateway claims them.

The gateway asks this route all the time, so the control plane also uses it
as a clock: at most once a minute in each process that has
`TR_AUCTION_PAUSE_EMAILS` on (off by default) and an enabled email service, a
call retries the pause emails of grants/overload that could not be sent. The retry runs after the answer has been sent and never changes it.

### grants/claim

Request: `order_id`, `gateway_id` (each 1 to 255 characters and at most 255
UTF-8 bytes, 400 beyond), `limit` (1 to 100, 400 beyond), `lease_seconds` (1 to
3600, 400 beyond). Response: `grants`, a list of

    grant_id, order_id, quantity, price, model, provider, reveal_provider,
    lease_expires_at

`quantity` is a number of requests. `provider` and `model` are the offer's
own strings, unchanged: the route's provider id and the public catalog model
id. For a plain grade, the gateway looks up that pair in its compiled list of
confidential routes. For an open grade (`<grade>-open`), the response entry
also carries `upstream_model`: the provider's own upstream model id from the
catalog's prepaid Credits endpoint (`upstream_id or model_id`), omitted if the
catalog no longer has that endpoint. Plain-grade grants do not carry
`upstream_model`. A grant whose pair the gateway does not have is settled at
once with `delivered_quantity` 0.

One holder per order and replay: single-holder admission and claiming run in
one transaction step per order, so concurrent calls cannot split an order
across two gateways or leave one holder with more than `limit` grants.
`limit` is the most grants the holder holds for the order after the call (if
it already holds fewer than `limit`, new grants are claimed up to `limit`).
The answer lists up to `limit` of the grants this `gateway_id` holds, oldest
first by `(created_at, grant_id)`, with the leases they have: a retry whose
first answer was lost gets the same grants back unchanged, and a `limit` below
what this holder already holds answers the oldest `limit` held grants, claims
nothing new and releases nothing. An order that does not exist, or whose
claimed grants another `gateway_id` holds, is 404 `not_found`.

### grants/renew

Request: `grant_id`, `gateway_id` (each 1 to 255 characters and at most 255
UTF-8 bytes, 400 beyond), `lease_seconds` (1 to 3600, 400 beyond). Response:
`lease_expires_at`. A grant that does not exist is 404, one that another
gateway holds is 409, and one that is not claimed (offered, settled or
lapsed) is 422.

### grants/settle

Request: `grant_id`, `gateway_id` (each 1 to 255 characters and at most 255
UTF-8 bytes, 400 beyond), `delivered_quantity` (0 to 1,000,000 in the body, 400
beyond; more than the grant holds is 422), `input_tokens`, `output_tokens`,
`cached_tokens` (each 0 to 10^15 in the body, 400 beyond; the weighted total
`10 * input_tokens + 40 * output_tokens + cached_tokens` is at most
`MAX_WEIGHTED_TOKENS` = 10^15, 422 beyond). Response:

    grant_id, status, charged_microdollars, provider_microdollars,
    fee_microdollars

What the gateway counts, for each delivered request with bound (I, M) and
provider usage (prompt P including cache reads, cache reads C, completion
O):

    output = min(O, M);  prompt = min(P, I);  cached = min(C, prompt);  input = prompt - cached

`input_tokens` is the sum of input, the uncached part only; `cached_tokens`
the sum of cached; `output_tokens` the sum of output. Cache writes count as
input and reasoning tokens as part of the completion. The control plane does
not know which requests a grant delivered, so it checks what it can: usage
with `delivered_quantity` 0, more delivered than the grant holds, a weighted
total above `MAX_WEIGHTED_TOKENS` (10^15), and a charge above what is left of
the order's hold are each 422 `pool_rule_refused`.

The token split stored for the buyer's usage record is the accepted
settlement's, written inside the settlement transaction only when the book
accepts the settlement (never before it, never on a refused settlement, and
never overwritten by a replay).

The charge is the usage at the grant's price, rounded to the microdollar;
the fee is `TR_AUCTION_FEE_BPS` of it, rounded down, and the provider gets
the rest. From a settlement with a charge the control plane credits the
provider's workspace and writes the buyer's usage record (below), and when
the order has become final it returns what is left of the hold. It does this
before it answers; if that fails the settlement still stands and the minute
job finishes it. The gateway makes no authorize, settle or refund call for a
pool request.

A grant may settle with `delivered_quantity` above zero and all three token
sums zero (see the table below). Then the charge, the provider's credit and
the fee are zero, no credit and no usage record is written, and the order's
open quantity still goes down by the delivered quantity. The same holds for
usage so small that the charge rounds to zero. Quantity that was not
delivered goes back to the book while the order is still working.

Replay: the same result from the same gateway returns the same answer. The
same means the same `delivered_quantity`, the same weighted token total and
the same money; a different result for a settled grant, and a settlement of
a grant that lapsed in the gateway's hands, is 409. A grant that does not
exist, that nobody has claimed or that another gateway holds is 404.

### grants/overload

Request: `grant_id`, `gateway_id`, `status_code` (100 to 599) and optionally
`detail` (at most 200 characters, no request content; a `detail` beginning
with `provider_account:` marks a failure of the provider's own account and is
counted whatever `status_code` is). Response: `offer_paused`.

The name is historical: the gateway calls it once for every request a
provider failed, whatever the failure, with the provider's HTTP status (504
for a connection failure or no answer in time). Each call is one report; a
repeated call is stored again and counts again when counted. The control
plane stores every report. A report is counted toward pausing the grant's
offer only when the offer is live when the report is filed and either its
status is in `TR_AUCTION_OVERLOAD_STATUSES` (401, 402, 403, 404, 408, 429
and 500 to 599 unless set otherwise) or its `detail` begins with
`provider_account:`; a report with neither is stored, logged and not counted,
and a report filed while the offer is not live is stored uncounted. When an
eligible live offer receives its first counted failure, the control plane
starts the provider cooldown. Concurrent reports for other offers of that
provider cannot open a second cooldown or extend its deadline. Matching and
claiming previously offered grants both honor the pause. Already claimed work
can settle. Before timed holds are enabled, the existing per-offer threshold
continues to apply and its undated holds still require manual resumption.

For an existing book, deploy all compatible readers and workers first. Then
run the Pool schema job with `--provider-cooldowns-only` before any general
schema application. It adds the nullable deadline and builds its index
concurrently. The column activates the new policy; only dated holds expire.

The gateway reports only failures of a provider call. A refusal the gateway
makes itself before any provider call (400, 413, 415, 422, and 501 for a
parameter it does not support on that route) is the request's final error:
the request counts in `delivered_quantity` with no tokens, nothing is
charged, and it is never reported through grants/overload. A 501 that a
provider answers is a provider failure and is reported; the control plane's
counted set is unchanged.

Pool providers are postpaid. An upstream status, including HTTP 402, does
not establish that anyone ran out of credit. A provider-side account or
credential rejection can also arrive as HTTP 400 or 422. The gateway treats it as a provider
failure, leaves the request open for a later grant, and reports it once
through grants/overload with that status and a `detail` that begins with
`provider_account:`. The control plane counts every report whose `detail`
begins with exactly that text (case-sensitive, at the start), whatever its
status, and counts every other report only when its status is in the counted
set. When a pause includes such reports, the email says that the provider's
account refused the request.

Pause emails are off by default (`TR_AUCTION_PAUSE_EMAILS`); the rest of this
section about them applies only when that setting is true. Turning it on also
sends the emails owed for pauses of the past day.

When the rule pauses an offer, the control plane sends one email to each
person who has access to the provider's portal, the view-only role included,
whose address is verified and not suppressed and whose account is active
(one email per lower-cased address; a suppressed address is not written
to). The cooldown notice names the provider, model, grade, observed upstream
status and UTC deadline; it does not speculate about billing. Both overload
and provider-side account rejections follow this notification path.

The email is sent by a process that holds the email credentials, and
delivery is recorded per person so each person gets the email once. The
minute tick job records the tick's heartbeat first and then tries every
unsent pause each minute (the one tried longest ago first, for up to a day);
its budget for emails also ends a delivery between two recipients, leaving
the rest for a later run without writing to anyone twice. When emails are
owed and the minute job cannot send them, it logs
`auction_tick.announce_unsent pending=<n> reason=<sender_disabled|credit_store_unavailable|book_not_open>`
at ERROR once per run, which costs one indexed count per run only in those
three cases. `book_not_open` is a run that the fence did not let through: a
book that was put back may have lost the record of an email it has sent, so
no process sends one until a run has verified the book. A route tries only
when its own process is able to send: right after the answer to the report
that paused the offer, and with orders/ready at most once a minute. Where the
routes cannot send, the email follows the pause by up to about a minute. If a person's message fails (the mail service
fails, the attempt runs out of time, or the process stops), that person is
tried again for up to a day, and the others are not written to twice. The
timed notice records an incident and its original deadline: delivery can
finish after the cooldown ends. Legacy manual-resume notices stop after
the offer is resumed. A provider that has nobody to write to (including when
every address is suppressed) gets none, and that is logged as an error.

A run that leaves a due announcement unsent says so at ERROR. Every log line
about the pause email has `.announce` in its name, so one filter covers
them, and none carries an email address, a user id or a workspace id. From
the minute job: `auction_tick.announced pauses=<n>` (INFO: what the run
sent), `auction_tick.announce_unsent` (above) and
`auction_tick.announce_failed error_type=<class>` (the email step raised).
From the delivery of one pause, each naming the offer:
`auction_overload.announce_failed` (the delivery raised),
`auction_overload.announce_send_failed` (a send raised),
`auction_overload.announce_not_sent reason=send_returned_false` (the mail
service did not take a message and raised nothing),
`auction_overload.announce_out_of_time sent=<n> outstanding=<n>` (the time
ran out with recipients left) and `auction_overload.announce_no_recipients`
(nobody to write to; this one is not retried). From the sweep:
`auction_overload.announce_not_attempted pauses=<n> reason=<budget_ended|over_limit>`
(pauses that were due and that the run did not reach). Two lines are not
errors: `auction_overload.announce_stopped` (INFO: the offer was turned back
on, nothing more is owed) and `auction_overload.announce_claim_lost`
(WARNING: another process took the delivery over). A pause that another
process claimed within the last five minutes is that process's to deliver
and is not due for this run. When one of the ERROR lines appears, the pause
stays in force and the announcement is retried every minute until its retry
day ends; if it is still unsent then (or at once for
`announce_no_recipients`), the operator tells the provider by hand.

Two limits of this version. A pause that turns one day old between the
sweep's selection and the claim is not attempted and not logged in that one
run; every earlier run that could not send it has logged an ERROR. And no
line says that a pause passed its retry day unannounced: the ERROR lines of
the runs during that day are the signal, so a pause whose lines continue to
the end of its day was not announced.

`offer_paused` is true when the offer was paused for errors as the answer was
built, whether this report did it or an earlier one, and also when the offer
is live but its provider is in a cooldown that another of its offers started. A grant that does not
exist, that nobody has claimed or that was last claimed by another gateway
is 404; the route checks only that the grant was last claimed by the
reporting gateway, so a report for a grant the gateway has already settled,
or one that lapsed in its hands, is accepted.

### What happened to one request, by the provider's answer

| The provider | The request | Tokens | Reported |
|---|---|---|---|
| answered with a result | delivered | counted as above | no |
| refused it as invalid (400, 413, 415, 422; a 400 or 422 that is the provider's own account problem belongs to the next row), or began an answer that ran past the gateway's total time limit | delivered: the error is its final result | none, so nothing is charged | no |
| failed (401, 402, 403, 404, 408, 429, any 5xx; a connection failure or no response headers in time counts as 504; a 400 or 422 that is the provider's own account problem, reported with a `detail` that begins with `provider_account:`) | not delivered: it stays open for a later grant | none | once, through grants/overload |

### The buyer's usage record

One record for each grant that was charged, written when the charge is
applied to the ledger, so that Pool work shows in the buyer's activity and
bill beside ordinary requests:

- its id is `pool-<book id>-<grant id>` (the book id is the 12 lowercase
  hex characters of the exchange database's `book_id` from
  `auction_book_identity`; the grant id is opaque text) when that fits
  in 128 characters and every character of `grant_id` is an ASCII letter,
  ASCII digit, `.`, `_`, `:` or `-`, and
  `pool-<book id>-<sha256 hex of grant_id>` (82 characters) otherwise, so it
  is written once however often the charge is retried;
- workspace and key: the order's workspace and the key the order was placed
  with;
- model: the offer's model. The requested model is the grade's alias
  (`trustedrouter/<grade>`);
- provider: `Pool`, or `<provider's name> via Pool` when the offer chose to
  be named;
- tokens: the three sums from the accepted settlement; cost: what the buyer
  was charged; usage type: credits; time: when the grant was settled.

The provider's credit and the usage record are both written before the
charge is marked applied, and both are idempotent, so a failure of either is
retried without doing the other twice. A settlement that charges nothing
writes no record.

Only the routes settle grants, and they store the token split with every
settlement that has tokens, so a charged grant lacks a stored split only when
it was settled straight through the book. In that case the usage record is
still written, once, with the right cost: its prompt tokens are the weighted
total divided by ten, rounded up, its completion and cached tokens are zero,
it is marked `usage_estimated`, and a WARNING `auction_usage.split_missing`
is logged.

### What the buyer is told when registration is refused

| The control plane answers | The gateway answers the buyer |
|---|---|
| `status: "rejected"` | 402, and the batch is not stored as a pool batch |
| 403, `pool_key_capped` and `key_limit_exceeded` included | 403 with the control plane's message |
| 429 with a type, `key_window_limit_exceeded` included | 429 with the control plane's message |
| 404 with a type | 401 |
| 409 or 422 | 400 with the control plane's message |
| 503 `pool_index_unavailable`, 503 `pool_unavailable`, a 404 without a type, a network error | 503, retryable |

The table says what the buyer is told. An answer it does not name (503
`service_unavailable`, a 500, a timeout), and the answers of its last row
that carry no type (a 404 without a type, a network error), also leave the
outcome unknown: whatever the buyer is told, the gateway follows the
unknown-outcome and resolution rules under orders/register above: the
gateway keeps its record and resolves it by replaying orders/register with
the same `order_id` and body or by asking orders/status or orders/cancel
until an answer about that order (the order itself, or 404 `order_not_found`
from orders/status or orders/cancel) arrives or the order's
`lifetime_seconds` plus a margin has passed, and never tells the buyer
"refused" while the outcome is unknown.

On a 404 without a type, a 503 `pool_unavailable` or a network error from
any of the eight routes, the gateway's worker goes quiet: it asks
orders/ready once a minute and logs nothing at error level. Turning Pool on
in the control plane needs no gateway release.

### Two rules these routes rely on and do not enforce

- **The run at the spot price.** At a final status with `on_deadline`
  "spot", the gateway runs the open requests on its ordinary lane, where
  each is authorized and settled as any batch item is. It changes each
  request first: `model` becomes the grade's alias (`trustedrouter/<grade>`;
  the bare grade name is not a model on the ordinary lane), and, unless the
  batch said `min_privacy` "open", `provider.min_privacy` is set to
  `"confidential"`.
- **Which models an offer may name.** A provider and model may be offered
  in a grade only if the model is in the alias pool of that grade's plain
  grade and that provider serves it on a current, non-retired Credits route
  (and on a confidential route for a plain grade), so that what a grade
  delivers and what its spot run falls back to are one list. Where offers are
  accepted is where this is checked.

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
  entry points, which apply the schema and run one tick and, when they are on,
  the pause emails still owed. `round_worker.py`: the process that does the latter every
  minute.
- The gateway's side (see "The gateway contract"):
  `routes/internal/auction.py`, the eight internal routes;
  `gateway_desk.py`, what they do with the book; `access.py`, the list of
  workspaces a first test admits; `overload.py`, the pause of an offer
  whose provider keeps failing and the email that goes with it;
  `usage.py`, the buyer's usage record, which the ledger worker writes
  when it applies a charge.
- Buyer order listing (`routes/console/pool.py`, `routes/pool_orders.py`):
  the console page `/console/pool` offers an "All" and "Open" filter
  (`?show=open`; any other value shows all orders). It keeps that choice
  across pagination links and shows "No open orders." when the open view is
  empty. "Open" means an order can still be filled: being placed
  (`pending_new`), waiting for a round (`new`), or partly filled
  (`partially_filled`). An order that was matched whole (`filled`) is not
  listed as open even while its granted work is still running. An Instant
  order is never listed as open, because it ends in the registering call.
  For programmatic callers, `GET /v1/pool/orders` (authenticated with a
  management key or management session, like `GET /v1/credits`) returns the
  caller's workspace orders newest first. It accepts `status` (`open` by
  default, or `all`), `limit` (1 to 100, default 50), and an opaque
  `before` cursor returned in `next_before`. Each entry carries the plain
  grade name, `min_privacy` (`open` or `confidential`), prices, counts, and
  credit totals, never provider names, offer ids, or API key hashes. The
  route answers 503 with `Retry-After` when Pool is off or its database
  cannot be reached. Known limit: the open list reads through the index on
  `(owner, created_at, order_id)` with `status` as a filter. For a
  workspace with a long order history and few open orders, a call reads
  that history until it has a page. The read is limited to 2 seconds and
  answers 503 past that. A dedicated index for open orders by owner is a
  later schema change.
- Tests: worked examples, property tests against independent definitions,
  exact-fraction checks for every money function, and schema tests against a
  real PostgreSQL (they run where `TR_CONFORMANCE_POSTGRES_DSN` is set, as CI
  sets it). The order book's tests run against the same PostgreSQL: each
  method's refusals, races between two connections, and seeded random
  sequences of operations whose every result is compared with what the pure
  rules predict. The views, the ledger worker and the service are tested
  against it too.
- Nothing runs yet. The eight gateway routes are the only code outside
  the package that refers to it, the gateway does not call them yet, and
  neither entry point is deployed as a job. The settings are off by
  default (`TR_AUCTION_ENABLED` is false and no database is named), and
  with them off every route answers 503 `pool_unavailable` and the tick
  logs that it is disabled and exits 0 ("How it runs" says what each job
  does when it is off or misconfigured). The fleet monitor knows
  the tick's heartbeat name and shows no row for it until a first
  heartbeat is recorded.

## Steps

1. The rules and the schema (done).
2. The book on PostgreSQL: place, cancel, run a round, claim, report, expire,
   each one transaction, tested against the pure model (done). The read
   views, the worker that applies the ledger instructions, and the service
   that runs the minute tick (done).
3. The internal routes for the gateway, the pause of an offer whose
   provider keeps failing with the email that goes with it, and the
   buyer's usage record (done). Still to do: the `pool` block on batches
   and on single requests; the run at the spot price at a missed deadline;
   the grant claim in the gateway worker (quill-cloud-proxy).
4. The provider's offer screen and statement (`routes/provider_pool.py`), the
   buyer's order screen (`routes/console/pool.py`) and the page of
   instructions for agents (`/docs/pool`) (done; hidden until
   `TR_AUCTION_ENABLED` is true, the page until that or
   `TR_AUCTION_DOCS_ENABLED` is). The minute clearing history is on NYTE's Pool page.
5. Sealed batches, for every kind of batch.

## Open problems

Review turned these up. Each belongs to the step that builds the part it
concerns.

- **What the ledger still lacks.** Holds, releases and a provider's
  proceeds all move through account balances (Money), which needed
  nothing new. Still missing: paying a balance out, which is planned
  through the payout rail the earnings screen already uses; a kind of its
  own for auction movements, so that reports need not read event ids; one
  credit per provider per pass in place of one per grant, if a busy provider's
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
  (Replaced: the offer pauses for 15 minutes and comes back on by itself, and
  the email is off by default. See grants/overload.)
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
