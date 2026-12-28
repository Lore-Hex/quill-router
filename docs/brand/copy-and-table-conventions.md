# Copy, chip and mobile table conventions

Rules for public pages. They apply to TrustedRouter pages first and to NY Token
Exchange (NYTE) pages after that. Source: the "NYTE Additions to the Brand Guide"
document and the brand review of 2026-12-15. Last updated 2026-12-21.

Sources:

- Google Doc: <https://docs.google.com/document/d/1wl60yf2K-Cc0MbRYvGo-dqCT8JLty5_LfKEvriEqJQ4/edit>
- Figma, mobile screen review: <https://www.figma.com/design/j3FDVsbmwZghHJ7m9lb6aL/NYTE--Specs?node-id=418-23>

Where this file and a source disagree, this file holds the later decision.

Follow the "Rules" sections. Do not act on anything under "Open, do not apply yet".

## How to apply

Work on one page category per pull request. Do not apply these rules across the
whole site in one change.

1. Capture the live page on a phone (390 px wide) and on desktop (1440 px).
2. List where the page breaks the rules below. Share the list before changing anything.
3. Apply the rules to that category only. If a rule lives in shared code that
   would change other categories, stop and say so before editing.
4. Capture the same views again and place them beside the first set.
5. If the work shows a rule is missing or wrong, update this file first, then the page.
6. Open the pull request and update the progress table.

### Progress

| Order | Page category | Reference page | Status |
| :- | :- | :- | :- |
| 1 | Compare pages | `/compare/models/deepseek/deepseek-v4-pro/vs/z-ai/glm-5.3` | Done |
| 2 | Model pages | `/models/z-ai/glm-5.3` | Done |
| 3 | Home | `/` | In review |
| 4 | SEO pages | `/abliterated-deepseek` and `/uncensored-ai-models` | In review |
| 5 | App and model usage rankings | `/encrypted-ai`, `/app-rankings` | In review |
| 6 | Long-output leaderboard | `/leaderboard/ultrafast` | In review |

Skipped, by phone traffic (Axiom, 3 to 21 Dec 2026): provider pages, the models
list, docs, other guide and blog pages, and the model and provider performance
pages. Together they had about 170 engaged phone visitors in 18 days, against
484 on the home page and 156 on the two SEO pages. They are not worked on as
their own rounds. Pick one up again only if its phone traffic grows.

## Rules

### Privacy levels

Four levels, strongest first. Each level includes the protections of the levels
below it. The level is the request's floor: it is set per request with
`min_privacy`, and if no route meets it the request is refused.

| UI label | Product level | Chips shown on a result |
| :- | :- | :- |
| Trusted | Trusted (`min_privacy: "trusted"`, privacy tier 4) | TRUSTED · CONFIDENTIAL · ZDR |
| Confidential | Verified confidential | CONFIDENTIAL · ZDR |
| ZDR | Zero retention | ZDR |
| Open | Standard | none |

- The level is named "Confidential" on the control and on the chip. Do not name
  the level "Verified". "Verified" is a status word with its own meaning (see Terms).
- "Open" is the option with no extra privacy filter. Use it in every privacy
  control and filter; never "Any". Other filters (for example Built in) keep "Any".
- Group heading: "Your rules". Field label: "Privacy".
- Control: one single-select segmented control, the four options in the order
  above, Trusted first. The label on the control is "ZDR"; the help line spells it
  out. One line of help text under the control describes the selected option.
- Trusted can be selected but is never the default.
- Exception: the homepage's skyline hero (Phil, 2026-12-27, split test). Its filter
  reads All, ZDR, Confidential, Trusted, weakest first, because "All" is the state
  the page opens in. There Trusted is lime and Confidential pale blue, the colours
  of the window blinds.
- Use the one shared component (RuleChips) wherever the control appears: Pricing,
  Get bids, Run a pilot, Help me choose, the agent listings and the Trust pages.

### Chips

- Rectangles. No pill shapes anywhere.
- Uppercase text, separated by a middle dot: `CONFIDENTIAL · ZDR · ≤ $5 / 1M`.
- In lists and tables show one privacy chip per row, the strongest level that
  applies: Trusted (ink chip), then Confidential (lime), then ZDR (purple), then
  Open (plain text with a hover note). Trusted is its own level, not a kind of
  Confidential.

### Eyebrows

- No eyebrow line at the top of any page. Remove it where it exists.
- Sub-pages keep their breadcrumb.

### Terms

Say exactly what is true. Use these terms in every UI string and doc.

| Term | Means | Write it like |
| :- | :- | :- |
| ZDR | Zero data retention. Spell out on first use; chip text and control label are ZDR. | Zero data retention (ZDR) |
| Confidential | Confidential compute: runs on verified hardware. | Confidential compute · Verified |
| Trusted | Verified routes from selected operators only, plus a separate review of each operator, including physical security. The review is TrustedRouter's own assessment, not an independent certification. | Trusted |
| floor | The lowest privacy level a request accepts, set per request with `min_privacy`. | Set the floor on each request. |
| gateway | The attested service every prompt passes through on its way to a model. It is what a buyer verifies, not their prompt. | Verify the gateway that handles your prompts. |
| E2EE | End-to-end encryption. Spell out on first use. | encrypted end to end |
| declared | The provider says so. | Region: us-east (declared) |
| verified | The evidence was checked. | Confidential compute · Verified |
| eligible / ineligible | A route meets, or fails, the buyer's rules. | 2 routes ineligible: retention |
| refused (fails closed) | No route met the rules, so the request stops. Never "downgraded". | No route met your rules. Request stopped. |
| receipt | A signed record of which route, model and provider served a request. Any tier; not a confidentiality proof. | Keep a receipt for any request. |
| metadata export | Per-request metadata sent to the buyer's SIEM over OTLP. The console calls it Broadcast; name Broadcast only as the place to set it up. | Send request metadata to your SIEM. Set it up in Broadcast. |
| estimated / billed | The price before the request, and on the receipt. | Estimated $[N] · Billed $[N] |
| fee | The 5.5% exchange fee, shown as its own line, never inside the price. | provider cost plus 5.5% |

### Words

- Avoid hype (seamless, cutting-edge, best-in-class), crypto words (coin, wallet,
  mint, Web3) and vague assurance (fully secure, enterprise-grade, bank-level,
  privacy-first).
- Use: route, list, quote, spot price, supply, demand, settle, reserve.
- NYTE pages only: write "NY Token Exchange" on first mention, then "NYTE". Use
  "Powered by TrustedRouter" only where the endorsement is needed.

### Tables and lists on phones (under 900 px)

Every list or table becomes a list of stacked rows that expand. Desktop keeps the
full table.

1. **Stack under 900 px.** Hide the table head. Each row becomes two lines: name
   and the + toggle on top, then privacy chip and price(s) below. Nothing scrolls
   sideways.
2. **Rows, not cards.** Separate rows with a 1.5 px rule. No outlines, boxes,
   shadows or rounded corners around a row.
3. **The whole row is the tap target.** Tapping anywhere on the row opens or
   closes it. Keep the + (it turns into –) as the visible state and as the real
   button for keyboard and screen-reader users. Links and info tips inside the row
   work on their own and do not toggle it.
4. **Shade edge to edge.** An open row, and a hovered row on desktop, gets the
   sunken background across the full width. Never shade individual cells. No rule
   between an open row and its detail; they read as one block.
5. **Three things per row: name, privacy, price.** On the model page Providers
   table, price means input and output price. A list may add one short line under
   the name when it explains why the row is there (Help me choose keeps "Suitable
   for" and the Best match label). The Models list shows a single "from" input
   price. Everything else (operator, cached price, 1M in + 1M out, first token,
   model ID, origin, context) moves into the expanded row.
6. **Logos stay in lists.** Show the provider or model logo beside its name.
   Do not remove logos from existing lists. (The source document says names in
   type with no logos; that rule is replaced by this one.)
7. **One privacy chip per row**, as described under Chips.
8. **The expanded row holds the full detail in four sections:** Retention,
   Location, Weight format, Price and speed. Keep every source link; links that
   leave the site get ↗. One column on phones, two on tablets, four on desktop.
9. **Prices in Pelikan Mono** with the unit in the row (for example "$0.06 in",
   "from $0.06 in / 1M"). Full-precision prices appear only in the expanded detail.
10. **Friendly name in the row, ID on expand.** Model and route IDs are Mono and
    live in the detail.
11. **Controls stay on one line.** Sort and filter segments do not stack on
    phones; let them scroll inside their own strip if they must. On the Models
    list, phones keep Search on the page and put the other filters behind one
    "Filters" button fixed in the lower right, showing the number of active
    filters. It opens a sheet that ends with "Show N models". Active filters stay
    visible as removable chips above the list.

Where the table rules apply:

- Model page, Providers table: all rules.
- Provider page, models table: all rules; the row is the model instead of the provider.
- Models list: rules 1 to 7, 9 and 10.
- Home, featured models list: rules 1 to 7, 9 and 10, as on the Models list. The
  opened row holds the model ID, exact input and output prices, context and the
  number of providers.
- Guide pages: all rules, for any table on the page.
- Performance pages, model and provider: all rules, for any table on the page,
  except the column list in rule 5 and the section list in rule 8. Those two
  are open for performance tables (see "Open, do not apply yet").

Any new public page, or new page type, follows all the table rules above from its
first version, unless this list gives its page type a narrower set. This list and
the progress table only track existing pages being brought up to the rules.

### Band on phones

From the brand review of 2026-12-15:

- The 4-line set on the model and provider pages is the right size. Use it as
  the reference.
- The 3-line set is too big. Bring it down to the reference size.
- The guide set is too small and thin. Bring it up to the reference size and
  weight.

The review gave no pixel values; take them from the 4-line set as built.

## Draft wording, not approved

These lines are placeholders. Do not ship them, or any rewrite of them, without
sign-off from a person.

- Help line, Trusted: "Verified routes from selected operators only, plus a
  separate review of each operator, including physical security."
- Help line, Confidential: "Runs on verified hardware, encrypted end to end.
  Includes zero data retention."
- Help line, ZDR: "Zero data retention: only providers that don't keep prompts or
  outputs."
- Help line, Open: "Any provider. Retention follows the provider's own policy."
- Default privacy level: ZDR, not yet confirmed.

## Open, do not apply yet

Leave existing pages as they are on these points until a decision is recorded here.

- **Quality tiers** (AAA · SOTA, A · Advanced, B · Professional,
  C · Efficient). They may be dropped. Do not build new UI on them.
- **Performance tables.** Which speed figures stay in the row on phones, and what
  the expanded row holds. The other table rules apply now.
- **Home hero colour.** Whether the move away from purple was intended.
