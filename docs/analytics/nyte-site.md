# NY Token Exchange site analytics

How NYTE (`nytokenexchange.com`) records visits and clicks, how to name a new
link or button, and how to count. Read this before adding a link or button to a
NYTE page, and before pulling any NYTE number.

## How an event reaches Axiom

1. `sites/token-exchange/analytics.js` runs on every NYTE page and posts each
   event to `https://trustedrouter.com/token-exchange/events`.
2. The server checks it against a fixed list (`ExchangeEvent` in
   `src/trusted_router/exchange_analytics.py`) and logs it. It drops visitors
   with Do Not Track or Global Privacy Control on, and visitors whose browser
   says it is a bot (`acquisition_request_is_automated` in
   `src/trusted_router/acquisition.py`).
3. The growth worker (`scripts/axiom_growth/`) copies logged events into the
   Axiom dataset `trustedrouter-marketing` about every 5 minutes.

Nothing is recorded for a browser that opened any NYTE page once with
`?tx_internal=1`, for example `https://nytokenexchange.com/?tx_internal=1`.
This is how the team keeps its own visits out. Do it once in each browser, on
each device. `?tx_internal=0` turns tracking back on.

The media kit (`/media-kit`) does not load `analytics.js`, so it records
nothing.

## Events

In Axiom every name has the `acquisition.` prefix, for example
`acquisition.nyte.cta_clicked`. Every NYTE event carries `event_id`, `_time`,
`page_path`, `site_domain`, `market` (`new-york`), `anonymous_fingerprint` (the
hashed visitor ID), `device_category`, the visit's campaign fields (`utm_*`) and
`referer_host` when there was one.

| Event | When it is sent | Extra fields |
|---|---|---|
| `exchange.landing_viewed` | A page is shown. Once per page load. | |
| `exchange.landing_engaged` | The page stayed visible for 10 seconds. Once per page load. | |
| `nyte.cta_clicked` | Any named link or button is clicked: main buttons, menu, footer and links out. Despite the name, not only calls to action (menu links since Nov 14, 2026; footer and in-page links from this change). The `cta` name, `position` and `page_path` tell them apart. Every click. | `cta`, `position` |
| `nyte.outbound_clicked` | Retired. Until this change, a click on a link to trustedrouter.com, github.com, calendly.com or a sister exchange sent this as well as `cta_clicked`. Older data still has it; do not count it. | `destination_host`, `cta` |
| `nyte.video_played` | The home page film starts. | |
| `nyte.form_submitted` | A form was accepted by the server. Today only `form=buyer_deck`. | `form` |
| `nyte.buy_step_1_viewed` … `nyte.buy_step_4_viewed` | A step of the `/buy` request flow is shown. | `unit`, `underlying_kind`, `grade` |
| `nyte.buy_completed` | The `/buy` request flow finished. | `unit`, `underlying_kind`, `grade` |
| `nyte.reserve_checkout_started` | "Reserve now by card" on `/buy`. | `unit`, `underlying_kind`, `grade` |
| `nyte.reserve_checkout_succeeded` | The visitor came back from a paid card checkout. | |
| `nyte.resale_listed`, `nyte.resale_withdrawn` | A holder lists or withdraws a reservation on `/manage-reservation`. | `grade` |

The server writes these itself, so they also count visitors with tracking off:

| Event | Meaning |
|---|---|
| `enterprise_brief_delivered` | One buyer deck was emailed. |
| `enterprise_security_pack_delivered` | One security pack was emailed. |
| `reserved_tokens_recorded` | Stripe confirmed a paid `/buy` reservation. |

`position` is `header`, `hero`, `close` or `section`. Footer clicks report
`section`; their `footer_` name tells them apart.

A visitor who follows a NYTE link to trustedrouter.com carries their visitor ID
with them. TrustedRouter events from that visit have `exchange_market` set to
`new-york` and an `exchange_visitor_fingerprint` that matches the NYTE events'
`anonymous_fingerprint`.

## Naming links and buttons

A click is only recorded when the link or button has a `data-cta` name.

- Every `<a>` and `<button>` on a NYTE page has `data-cta`, unless it only
  changes the page in place (see below).
- A name uses lowercase letters, digits, `_` or `-`, at most 40 characters.
  The server rejects anything else.
- Start with where it is: `nav_` in the header and menu, `footer_` in the
  footer, otherwise the page, for example `pool_send_batch` or
  `maple_rerun`.
- One name means one thing on every page. Two links that do the same thing
  share a name, for example `provider_deck` on `/suppliers` and
  `/neocloud-accelerator`. The `page_path` and `position` fields tell them
  apart. When two such links sit in the same place on one page, give the
  second a page name, for example `api_key` (Start free) and `home_api_key`
  (the hero sentence link) on the home page.
- Names that existed before this rule keep their old name so counts stay
  comparable: `api_quick_start`, `buyer_deck`, `provider_deck`, `api_key`,
  `documentation`, `apply_provider`, `spare_capacity`, `open_source_stack`,
  `operator_guide`, `index`, `download_apple_silicon`, `download_intel_mac`.
- Put `data-cta` right after the tag name: `<a data-cta="pool_console" href="…">`.
- Page addresses have one part only (`/pool`, not `/pool/prices`). The server
  rejects longer ones.

**Controls that change the page in place have no name.** They are: the skip
link, the phone menu button, menu group toggles, back to top, code copy and
scroll buttons, tabs, the dialog close button and the market rail arrows. Any
other control of this kind gets `data-no-cta`, for example the `/buy` step
buttons (each step already sends its own event), the block +/− buttons and
the `/pool` time range buttons.

**Forms.** A form that sends `nyte.form_submitted` (with its own `form` name,
only after the server accepted it) marks its submit button `data-no-cta`, so one
submission is one event. A form that sends no event names its submit button.

`sites/token-exchange/test_analytics_names.py` builds every NYTE page and fails
when a link or button has neither. Links that JavaScript adds after the page
loads are not covered by that check: name them in the script.

## Counting rules

1. **Count events by `event_id`, never by rows.** The worker has sent the same
   event to Axiom many times (Nov 25 to 28 and from Dec 8, 2026). Use
   `dcount(event_id)`.
2. **Count visitors by `anonymous_fingerprint`, and call them visitors, not
   people.** A visitor is one browser. The same person on a phone and a laptop
   is two visitors; a private window is a new visitor each time. Visitors with
   privacy signals on are not counted at all.
3. **Count clicks from `nyte.cta_clicked`.** One click is one event. Where a
   link goes is in its name. Before this change, links out also sent
   `nyte.outbound_clicked`; never add it to `cta_clicked`.
4. **Prefer visitors to clicks and views.** One visitor can click a button many
   times and load a page many times. Every click is still recorded on
   purpose: repeat clicks on one button can mean the button looks broken
   (query below).
5. **Buyer decks: count `enterprise_brief_delivered`,** not
   `nyte.form_submitted`. One request writes both; the server event also covers
   visitors with tracking off.
6. **Leave out bursts:** 4 or more new visitors in the same 5-minute window,
   unless a known press or campaign link explains them. Most are our own
   testing. Say when you did this.
7. **Always give** the dates in UTC, what a percentage is "of", and the newest
   event time in the data (query below).
8. **Small numbers:** under about 30, give the number, not only a percentage,
   and do not call a small difference a result.

## Ready-made queries

Set the dates in the first line. All of them read `trustedrouter-marketing`.

Newest event (check this first; if it is old, recent numbers are missing):

```apl
['trustedrouter-marketing']
| where _time > ago(7d) and market == 'new-york'
| summarize newest=max(_time)
```

Visitors and page views per page:

```apl
['trustedrouter-marketing']
| where _time >= datetime(2026-11-11) and _time < datetime(2026-11-25) and market == 'new-york'
| where event == 'acquisition.exchange.landing_viewed'
| summarize visitors=dcount(anonymous_fingerprint), views=dcount(event_id) by page_path
| order by visitors desc
```

Where visitors land first:

```apl
['trustedrouter-marketing']
| where _time >= datetime(2026-11-11) and _time < datetime(2026-11-25) and market == 'new-york'
| where event == 'acquisition.exchange.landing_viewed'
| summarize arg_min(_time, page_path) by anonymous_fingerprint
| summarize visitors=count() by page_path
| order by visitors desc
```

Clicks per button on one page:

```apl
['trustedrouter-marketing']
| where _time >= datetime(2026-11-11) and _time < datetime(2026-11-25) and market == 'new-york'
| where event == 'acquisition.nyte.cta_clicked' and page_path == '/'
| summarize visitors=dcount(anonymous_fingerprint), clicks=dcount(event_id) by cta, position
| order by visitors desc
```

Buyer deck: visitors who opened the form, and decks emailed. The form opens from
the menu (`nav_deck`) and the footer (`footer_deck`); `buyer_deck` was the home
hero button, kept here so earlier periods still count:

```apl
['trustedrouter-marketing']
| where _time >= datetime(2026-11-11) and _time < datetime(2026-11-25) and market == 'new-york'
| where (event == 'acquisition.nyte.cta_clicked' and cta in ('buyer_deck', 'nav_deck', 'footer_deck')) or event == 'acquisition.enterprise_brief_delivered'
| summarize visitors=dcount(anonymous_fingerprint), events=dcount(event_id) by event
```

What NYTE visitors did on TrustedRouter afterwards:

```apl
['trustedrouter-marketing']
| where _time >= datetime(2026-11-11) and _time < datetime(2026-11-25)
| where exchange_market == 'new-york' and site_domain != 'nytokenexchange.com' and event startswith 'acquisition.'
| summarize visitors=dcount(exchange_visitor_fingerprint), events=dcount(event_id) by event
| order by visitors desc
```

Leaving out bursts (rule 6). The first query lists the burst windows. The
second shows how to keep only visitors outside them, here for home page clicks:

```apl
['trustedrouter-marketing']
| where _time >= datetime(2026-11-11) and _time < datetime(2026-11-25) and market == 'new-york'
| where event == 'acquisition.exchange.landing_viewed'
| summarize first_seen=min(_time) by anonymous_fingerprint
| summarize new_visitors=count() by window=bin(first_seen, 5m)
| where new_visitors >= 4
```

```apl
let base = ['trustedrouter-marketing']
| where _time >= datetime(2026-11-11) and _time < datetime(2026-11-25) and market == 'new-york';
let first = base
| where event == 'acquisition.exchange.landing_viewed'
| summarize first_seen=min(_time) by anonymous_fingerprint
| extend window=tostring(bin(first_seen, 5m));
first
| join kind=inner (first | summarize new_visitors=count() by window) on window
| where new_visitors < 4
| project anonymous_fingerprint
| join kind=inner (base | where event == 'acquisition.nyte.cta_clicked' and page_path == '/') on anonymous_fingerprint
| summarize visitors=dcount(anonymous_fingerprint) by cta
| order by visitors desc
```

Repeat clicks: the same visitor clicking the same button 3 or more times
within 10 seconds. A button that keeps showing up here may look like it does
nothing. Exactly 10 clicks in a few seconds on desktop, minutes apart, is
usually a test script, not a visitor:

```apl
['trustedrouter-marketing']
| where _time >= datetime(2026-11-11) and _time < datetime(2026-11-25) and market == 'new-york'
| where event == 'acquisition.nyte.cta_clicked'
| summarize t=min(_time), v=any(anonymous_fingerprint), cta=any(cta), page=any(page_path), device=any(device_category) by event_id
| summarize clicks=count(), first=min(t), last=max(t), device=any(device) by v, cta, page
| where clicks >= 3 and (last - first) / 1000000000 < 10
| summarize visitors=dcount(v), bursts=count() by cta, page, device
| order by bursts desc
```

## Measuring a change

NYTE is published by hand, so the deploy time is not in git. Write down when a
change went live (UTC), then compare equal periods before and after, for example
14 days each, using the queries above with the same filters. Check the newest
event time first.

## Changes to what is counted

A change here moves the numbers without any change in traffic. Record each one
with the date it went live.

| Live from (UTC) | Change | Effect on numbers |
|---|---|---|
| _fill in on publish_ | Every header, footer and page link and button on NYTE got a `data-cta` name. The home hero links were renamed: `hero_pricing`, `hero_api_key`, `hero_confidential`, `hero_pool`, `hero_suppliers` became `home_…`, and `start_free` became `api_key`. `nyte.outbound_clicked` is no longer sent. | Clicks that were not recorded before (footer, most links within NYTE) now are, so click counts rise from this date. Links out are counted once, from `cta_clicked`, under their own name instead of `cta=source`. |
| _fill in on publish_ | The home hero's "Get the buyer deck" button was removed. It was the only element reporting `cta=buyer_deck`. | `buyer_deck` clicks stop from this date. Deck form opens are now `nav_deck` and `footer_deck` only, so count all three names when a period spans this date. |
