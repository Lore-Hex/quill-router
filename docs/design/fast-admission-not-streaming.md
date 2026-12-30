# Fast admission step 17: requests that do not stream, and requests with an image

Status, 2026-12-26: the code is written and off, with its readers, and nothing of
it is turned on. How it is turned on, and back, is in
`docs/runbooks/fastpath-deploy.md`, "Requests that do not stream". It comes before
step 15
(`fast-admission-messages.md`); steps are numbers that the code has, so this one
takes the next free number and not a place in the row.

It adds one step to `fast-admission-terminals.md` (section 8), whose words it
uses: a leased row is *marked* when the auditor writes its settle's records, and
the edge *answers* a settle when it settles it without Python.

## 1. What steps 8 to 14 leave with Python

They take a chat or responses **stream** whose settle comes with a **ticket**.
Two kinds of leased request fall out, and both are common:

| Request | What it misses | Why |
|---|---|---|
| does not stream | the mark, so Python writes its records, two commits or more a settle | a row is marked only when it has its prices (terminals, 4.1), and only Stage D's streams freeze them |
| has an image | the ticket, so its settle comes on the older wire, which the edge passes to Python | `authorize_additions` gives none to a body that has `input_modalities` |

The gateway sends `input_modalities` for one case only, a message with an image,
and then as `["text", "image"]` (`RequestInputModalities`). #1609 brought the
field in for routing and left tickets as they were on purpose. Nothing about the
price asks for that: a chat settle charges the reported tokens at the endpoint's
rates and never reads the field.

`/v1/messages` is a far smaller part of the settles, and needs a gateway release
besides.

## 2. What changes

**Prices.** A leased chat or responses request that does not stream freezes its
candidates' prices on its row at admission, as a stream does, and is priced by
them. It is the rule that such a request with a ticket goes by already: the ticket
has the prices of its admission. The price differs from today's only when the
catalog's entry was replaced between authorize and settle.

**The row.** It gets `pricing_snapshot`, `heartbeat_seq` 0 as every row with frozen
prices has, and a reason of its own in `stage_d_reason`:
`leased_not_streaming`. `not_streaming` can not serve. It is what every such
request gets, the ones that are not leased, not paid with credits or have a fee
among them, so it would not say that the row was let in here; and it depends on
the heartbeats' switches, which have nothing to do with this.

**The mark.** `settle`, and never the second one: there are no heartbeats.

**The answer to authorize** stays as it is, byte for byte. `stage_d` is not
eligible, for the reason it says today: `not_streaming`, or that of a gate that
Stage D asks before it, as `stage_d_disabled` for a key with a strict budget.
The new reason is the row's alone. `candidate_cost_reporting` is false, and there
are no `candidate_prices` or `cap_micro`. So no gateway has to know, and a gateway
that is older or newer behaves as before.

**A heartbeat** for such a row is refused, `out_of_cohort`. Today Python takes one
for any row with frozen prices when the call says that it streams
(`storage_gcp_stage_d.py`), so this has to come first: a heartbeat would write on
a row that nobody expects one on. The reaper gets the same condition.

**Who is let in.** One rule, the same in Python and at the edge: leased; route
`chat.completions` or `responses`; does not stream; every candidate paid with
credits at standard prices; no receipt fee, markup, extra cost, partner or batch
price; no `service_tier`, which no leased request has; an accepted boot; and no
frozen prices of another kind. Of these only "leased" and "does not stream" are new.
Neither side asks Stage D's own switches, so a key with a strict budget and no limit
is let in too, whatever the switch for its streams says.

**Images.** `input_modalities` with nothing but `text` and `image` no longer keeps
a ticket from a request. Audio, video and `null` do, as today.

**What stays out**: `/v1/messages` (step 15 has the same rule for it), decide, embeddings, speech,
transcription, fetch, video, and streams of strict keys. Abliterate's estimated usage
and Featherless's quote stay out too: each has frozen prices and a reason of its own,
which the settle and the answer to authorize go by.

## 3. What a customer can notice

What a stream's customer can since step 8 (terminals, 4.6), and nothing else. The
settle's answer has the cost at once. The generation, the activity and the key's
usage show when the auditor has written them, seconds later, where Python writes
them before it answers today. `/v1/settlements` asks the lease in between.

A hold whose settle never comes ends as today: uncharged. It has no heartbeat, so
no snapshot to charge it by, and neither the owner, the auditor nor the reaper may
take the frozen prices for one.

A charge above the hold is taken whole, as today, by the owner, the drain log and
the auditor alike.

## 4. Settings

All absent or off at first, and then no byte changes, on a row, in an answer or in
the policy.

| Setting | What it does |
|---|---|
| `TR_FASTPATH_NOT_STREAMING_PERCENT` | the workspaces, by their share at step 17, whose leased requests that do not stream freeze their prices and are marked, all but a hundredth of them |
| `TR_FASTPATH_EDGE_SETTLE_NOT_STREAMING` | the edge answers their settles where step 11's settings have it answer; without it the edge prices each marked one with a ticket beside Python and compares |
| `TR_ASYNC_SETTLE_IMAGE_INPUT` | a request with an image can get a ticket |

There is no setting for frozen prices without marks. The auditor compares each
unmarked leased settle with Python's rows already, whether it streamed or not, and
goes on for the hundredth, which has its prices frozen and no mark.

A percent above 0 is refused unless every workspace is marked for its streams
(step 8 at 100): the admission digest that a marked row needs is sent for those.

## 5. Order

Readers first. The first change can read such a row and writes none:
`billing_pricing_snapshot`, `not_admitted_so`, the heartbeat's and the reaper's
condition, `parseOpenMarkedRow`, `frozen` and `holdCandidates` of the auditor. In
it `lease_mark` and `Staged.Finish` ask whether the row is a stream's before they
mark it as one, and the edge (`edge/settle.go`) whether the ticket is a stream's
before it answers.
Without the first, a row that only has frozen prices would be marked at once, since
every workspace is, and with the second mark from step 12 on. Without the other, a
node of this release would answer such a settle where step 11 has it answer, with no
setting that stops it.

The writers follow in the next change, off, with the settings and the policy's three
members. A node refuses a policy with a member that it does not know, so no setting
goes on before every node and every router runs a release with both changes. Then,
each in production before the next, and none before step 11 answers for all:

1. a tenth and then all of the percent, with a half between them when the tenth has
   too few, or a quarter in the tenth's place when it gets next to none (terminals,
   8.1), the edge comparing every settle of a marked one that has a ticket;
2. images get tickets, and the edge answers a marked stream's with one from then on,
   since step 11 does. Not before 1 is at all: a settle with a ticket that is not
   marked costs Python more commits than one on the older wire, and a marked one
   costs none either way;
3. the edge answers.

Steps 12 to 14 are about heartbeats, which these requests have none of, so this step
does not wait for them. One of the two moves at a time, so that a difference has
one cause.

## 6. What each size is read by

The gates of step 8 and step 10 (terminals, 8.1), counted apart. Streams alone
would fill them: they share the hundredth's count, the auditor's `compared` and the
edge's totals.

- The hundredth is by step 17's number, for the workspace's share and for the
  authorization's, and Python counts it as `step=17`.
- The edge adds to its line of totals `not_streaming={...}`, the ends of those
  settles, which stay in `totals` too, as `held_back` is written. One that is in both
  is counted there once more, as `held_back.<word>`.
- `close_off.py held-back` takes `--not-streaming`, and then reads step 17's
  hundredth, of which ten have to have been compared.
- `comparison_day.py --of settle --size` takes `--not-streaming`, with a word for
  what the edge does with these settles. `compared` is for the sizes of the percent,
  while it leaves them to Python: a thousand of them were compared. `answered` is for
  the one after the edge's own setting: a thousand of them were answered, and ten
  compared. What differs anywhere in the totals stops a size as today, streams too. So
  does an answer to one of these in the first, and a comparison beside the hundredth in
  the second.

The alerts need nothing new: a difference, a quarantined settle and a hold that is
overdue page whichever kind of request it was.

## 7. The way back

Each setting back to what it was, and a deploy. A mark does not change, so requests
that are under way keep theirs and are settled by it.

**Once a percent has been above 0, neither the routers nor the nodes go back below the
first change.** A release from before it can not read such a row, settled or not, and
the row is read for as long as it is there: by the customer's billing and settlement
pages, the gateway's recovery, a retry that comes late, and the auditor, which writes
and compares a lease's records after the lease has closed. Most rows go some days after
they have been ended for thirty; one that waits for a dead intent or a quarantined
settle has no such end. So the settings stop new rows, and a fault in what reads them
is mended by a newer release.

## 8. Tests

- The shared cases of authorize, the policy, the marked rows, the settles and the
  full records get such a request, with the settings on, in Python and in Go. The
  files of today stay as they are, byte for byte, with them off.
- Each guard of section 5 has a test that fails without it: a row with frozen
  prices that does not stream gets no mark while the percent is 0, never the second
  one, and no heartbeat.
- A hold that is never settled ends uncharged on the three ways that section 3
  names.
- `edge_settles_v1.json` has a case that refuses a row with the reason
  `not_streaming`. It stays, since that reason still marks nothing.

## 9. Looked at and left

- **Streams of strict keys without a limit** have a switch of their own
  ([`fast-admission-e2-strict-keys.md`](fast-admission-e2-strict-keys.md),
  section 10). Nothing here waits for it.
- **Workspaces below the trust tier that leases ask for** stay on Python. That is
  a decision about risk and not a gap.
