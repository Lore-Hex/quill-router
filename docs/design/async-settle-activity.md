# What an async settle says of its request

Status: the routers and the nodes read it, and the setting that lets the gateway
send it is on ("The order", step 3).

## The gap

An `async-v1` settle says what to charge and nothing else
(`async-settle-outbox-v1.md`, 3.2). The older wire's settle also said which app
sent the request, which client library, how long it took and how it ended. A row
of `tr_generation` made from an async settle has defaults in their place:

| Field | What the row says without it |
|---|---|
| `app`, `http_referer`, `app_categories` | the gateway's own default name, and nothing |
| `client` (library, language, version …) | nothing |
| `user`, `session_id` | nothing |
| `elapsed_seconds`, `first_token_seconds` | nothing, so no speed either |
| `finish_reason` | `stop` |
| `gateway_request_id` | nothing (the authorization's own row has it) |
| `synthetic` | no |

The money is right. What goes wrong is all that reads these rows for something
else: the activity page, the public list of apps, the speeds of providers.

## The member

The body may hold one more member, `activity`, beside its five:

```json
"activity": {
  "v": 1,
  "app": "Example App",
  "finish_reason": "stop",
  "elapsed_ms": 1840,
  "first_token_ms": 310,
  "synthetic": false,
  "user": "u-1",
  "session_id": "s-1",
  "http_referer": "https://example.com",
  "app_categories": ["cli-agent"],
  "gateway_request_id": "rlog_0123456789abcdef0123456789abcdef",
  "client": {"source": "stainless", "sdk": "openai-python", "lang": "python"}
}
```

`v`, `app`, `finish_reason` and `elapsed_ms` are always there. The rest is left
out when there is nothing to say. The limits are those of the older wire's
fields, and the rules are in `services/settle_activity.py`. A time is a whole
number of milliseconds and at most a day. An `http_referer` must be a web
address (`http` or `https`, with a host), because the header can hold any text:
the gateway leaves out one that isn't, as the older wire does. Space at a text's
ends is taken off before the text is looked at, on both wires. The client's
words of a fixed list (its `source`, `sdk` and the like) are the exception: one
with space at its ends is not of the list, and the settle is refused.

These are the same facts, under the same limits, that the gateway sends with a
settle on the older wire. No word of a prompt or an answer is among them.

## What it does not do

- **It prices nothing.** Neither the ticket nor `terminal`'s hash covers it, and
  no part of the charge, the usage or the identity is read from it.
- **It doesn't make a settle another one.** The gateway builds a settle once and
  sends the same bytes on every try. Should one come again that says something
  else here, it is the same settle, it charges nothing more, and what the first
  one said is kept wherever the first is known: in the outbox, in the memory of
  the process that took it, and in the authorization's own record. Of an
  authorization with a mark, the lease has the first one's charge and the digest
  of its record, not the record. There the second is told to come again until
  the auditor has written the first one's record, and is then answered from it.
- **A refund has none.** A body with it whose `terminal_kind` isn't `settle` is
  taken, and it is left aside.

## Who reads it

The router puts it into the row that it makes for the outbox, under the older
wire's names (`SettleActivity.settle_fields`), so both wires lead to one row by
one way (`Generation.from_settle_body`).

The edge reads it too (`fastpath/internal/asyncsettle/activity.go`) and writes
the same full record, byte for byte: `edge_settles_v1.json` holds cases for the
least and the most of it, and each limit. The two readers may differ in one
direction. What Go doesn't take goes on to the router as `body`, which takes it
or refuses it, so Go may be the stricter one. What Go takes, Python must take.
Go is stricter about web addresses: it takes the common form alone, with a host
of plain letters, digits, points and hyphens.

A request of our own monitor has the monitor's name as its app, whatever the
settle says (`authorization_is_synthetic`, as on the older wire). The router
writes these, and the edge passes them on (`monitors`). A settle of the monitor
without `activity` is written as before, by either.

Any fault in it refuses the whole settle with 400, like a fault anywhere else in
the body. The gateway then sends the settle again without it, once for all its
further tries: the facts are lost, and the settle is not.

## The order

A router or a node from before this refuses a body with a member that it doesn't
know. So:

1. The routers read it, in every region.
2. The nodes read it: a release of the edge, and its pin.
3. `TR_ASYNC_SETTLE_ACTIVITY=true` on the routers. Each answer to an authorize
   that has a ticket then also has `settlement_activity: true`. The edge asks a
   router for its tickets and passes the word on, so the one setting covers its
   answers too, and nothing of it is in the edge's policy. It is off until 1 and
   2 are done, and is the way back for all that follows. A node from before 2
   takes no ticket from a router that says it, and its requests settle on the
   older wire. It is one element of `ENV_VARS` in `scripts/deploy/rollout.sh`,
   and `tests/test_edge_policy_new_members.py` holds its value, which it refuses
   with a pinned node release that doesn't read an `activity`.
4. The gateway sends it when the answer to that request's own authorize said so.
   It builds the settle once and sends the same bytes on every try, but for one
   that was refused with it.

While 3 is on, no router and no node from before 1 and 2 may serve.
The way back of 3 is `false`, in the script and in that test's `ACTIVITY_DEPLOYED`
in one change, deployed to every region. An older release is deployed, or pinned
for the nodes, only if this exits 0 with it in place of `HEAD`, or once 3 has been
`false` in every region for as long as a ticket lasts, which is 300 seconds at
most:

```bash
git merge-base --is-ancestor 9cecf4f375a344e63c14c3e23b853c10f4e75114 HEAD
```

A settle that is still on its way then loses its facts and nothing else. An older
node leaves one with an `activity` to the router, and an older router refuses it,
so that the gateway sends it again without.

A settle is counted by its kind (`settle_shapes`), which `activity` doesn't
change.

## What stays open

- **The routes that failed before one answered** (`route_fallbacks`,
  `route_failures`) aren't in it. The older wire has them. They feed a log line
  of recovered failovers and each router process's own hint that a provider is
  out of funds. A request that failed altogether is refunded on the older wire
  and still says so.
- **Rows that are written already** are not filled in.
