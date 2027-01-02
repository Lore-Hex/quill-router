# First-Party Acquisition Attribution

TrustedRouter measures paid and organic acquisition internally. It does not
send downstream conversion events or customer activity to Google Ads, X, or
another advertising platform.

## Collection Boundary

The public website captures an encrypted, authenticated, HttpOnly,
SameSite=Lax cookie for 90 days. Production sends it only over HTTPS. The
cookie contains:

- an anonymous random identifier
- first and last source, medium, campaign, term, and creative
- first and last landing path and external referring host
- keyed, non-reversible fingerprints indicating a Google or X click
- for a Google ad click only, Google's click identifier inside the encrypted
  cookie so a later conversion can be attributed without browser tracking code
- capture timestamps

The cookie and durable attribution record never contain prompts, outputs, raw
API keys, BYOK keys, email addresses, payment credentials, request bodies, IP
addresses, or full referring URLs. X `twclid` values are converted immediately
to a keyed HMAC fingerprint and discarded. Google `gclid`, `gbraid`, and
`wbraid` values are fingerprinted for internal reporting and also retained only
as encrypted ciphertext for a maximum of 90 days. They never appear in logs,
public APIs, dashboards, or plaintext database fields.

Requests carrying `Sec-GPC: 1` or `DNT: 1` do not create or use attribution.
Known crawler, link-preview, prefetch, and prerender requests do not receive
attribution cookies.

## Durable Record

At first account creation, the campaign context is written once under the new
workspace in Spanner's generic entity store. The record keeps first touch
immutable and updates last touch in the browser before signup. Repeated OAuth
callbacks and duplicate signups cannot overwrite the original acquisition
record.

## Funnel Events

Structured metadata-only events are shipped through the existing Axiom logger:

1. `acquisition.landing_viewed` (every page load; bounce rate = 1 - engaged / viewed)
1. `acquisition.landing_engaged`
2. `acquisition.sign_in_opened`
3. `acquisition.signup_completed`
4. `acquisition.api_key_created`
5. `acquisition.first_successful_api_call`
6. `acquisition.free_credit_exhausted`
7. `acquisition.checkout_started`
8. `acquisition.payment_method_saved`
9. `acquisition.credit_purchase_completed`
10. `acquisition.retained_api_usage_7d`

For per-page views and engagement, group by `page_path`, the same-site page
that sent the event. `landing_path` remains the original campaign landing;
a signed-out visitor who opens `/console` or `/console/api-keys` from an app or
another site lands there, not on the home page it redirects to, even without campaign tags;
`signup_path` is the page where sign-up started. Missing page referrers and
historical events without `page_path` export as `(unknown)`, never as the
campaign landing. Page paths use the exporter's existing privacy filters.
Sign-in opens and mode switches carry `page_path` too, and every browser event
carries `device_category` (desktop, mobile, tablet or unknown, from the user
agent; the user agent itself is never kept).

`acquisition.page.clicked` comes from one shared click tracker in
`frontend/src/dashboard.ts` on every page that loads it. It records only fixed
labels: `click_section` (site_menu, header, body, footer), `click_kind`
(sign_in, sign_in_returning, link, outside_link, same_page, copy, expand,
button), and for links
`destination_path` (exported as a page name) or `destination_host`. Model page
controls that would otherwise look alike also send `click_element`, from
`data-track-element` in the template: hero, quickstart, closing (the three
"Start building" buttons), provider_sort, provider_details (opening or closing a
provider row, on its toggle or anywhere on the row), code_tab and model_bar (the
button in the bar that follows the reader). The two uncensored-model guides use
model_bar too; it replaced a header button there, named hero, that was live for
a few days from 2026-12-27. Clicks on bare
provider rows were not recorded before this field existed, so compare
provider_details only with later data. A row click that only selects text
counts too. The three button names are for signed-out visitors: signed-in
visitors get console links there, which log as plain links (this covers the
bar, which signed-in visitors see too). Clicks from
the hours around the first release can appear twice, once without a name, until
the analytics worker is on the same version; start any baseline the day after. Adding a name means updating the lists in
`dashboard.ts`, `routes/acquisition.py` and `scripts/axiom_growth/model.py`; a
test keeps them equal. Never link
text, queries or fragments. Clicks inside dialogs are skipped, and one page view
sends at most 30 clicks.

`public.page_view` is a server-request metric and is deliberately labeled
`measurement_tier=server_request`. Paid-landing reports should use
`acquisition.landing_engaged`, which is emitted only after JavaScript has seen
the document remain visible for 1.5 seconds. Compare unique click fingerprints,
not raw server pageviews, with ad-platform clicks.

Workspace and anonymous identifiers are SHA-256 fingerprints in logs. Purchase
amounts remain integer microdollars. Stripe, PayPal, and stablecoin events are
recorded only after the credit ledger's existing idempotency check succeeds.
The first API call is recorded only after settlement commits. The seven-day
event is recorded on the first successful settled call at least seven days
after signup.

`free_credit_exhausted` is claimed only when the authoritative typed ledger
shows settled prepaid usage at or above the starter grant. The check runs after
an insufficient-credit authorization or when checkout begins, outside the
successful inference path. `checkout_started` is claimed after Stripe or PayPal
successfully creates a checkout session. `payment_method_saved` is claimed only
after Stripe confirms a reusable payment method. All three are
once-per-workspace milestones. Checkout and saved-payment-method events remain
first-party only.

Attribution writes are failure-isolated. They cannot fail signup, inference,
settlement, payment acknowledgement, or streaming.

## Advertising Platform Boundary

TrustedRouter does not load Google Analytics, Google Tag Manager, a Google Ads
browser tag, an X pixel, or another advertising SDK. It exposes no conversion
CSV feed.

The former Google Data Manager integration remains disabled in production.
Its scheduler is paused, its Cloud Run job is configured with
`TR_GOOGLE_DATA_MANAGER_ENABLED=false`, and production configuration rejects
attempts to enable it. First-party campaign reporting stays inside
TrustedRouter.

## Campaign Conventions

Every paid destination must set:

```text
utm_source=<google|x>
utm_medium=<paid_search|paid_social>
utm_campaign=<stable_campaign_name>
utm_content=<creative_name>
```

Google and X click identifiers can be appended by their respective auto-tagging
features. Creative-specific `utm_content` values are required so Axiom can
compare privacy, migration, and reliability messages within one campaign.

### Creative IDs in telemetry

Keep `utm_content` in tracking URLs and encrypted attribution records. Each
funnel event also emits that identifier as `creative_id`; conversions include
`first_creative_id` for the original touch. Axiom's content-field privacy
scrubber intentionally removes `utm_content`, so reporting normalizes
`creative_id` before aggregating. Prompt, output, and secret scrubbing remains
enabled, including secret values accidentally supplied as creative IDs.

The funnel report can recover historical redacted IDs from structured
first-party Cloud Logging. Recovery requires a unique match on the anonymous
fingerprint, event, source, medium, campaign, landing path, and experiment
identifiers. It enriches existing Axiom rows without adding events or payment
amounts. The evidence must cover the grouped event count and match its first
timestamp within five seconds. It never guesses from a campaign name or another visitor. Remaining
redacted records are shown as `(unattributed)` and cannot qualify as an
experiment winner. JSON reports include recovered/unresolved record counts
under `creative_attribution`. This recovery is read-only and sends no data to
advertising platforms.

The CLI splits Axiom's 1,000-row results into non-overlapping time windows.
If a window cannot be read completely within the query/row limits, the report
fails instead of publishing a truncated funnel.

## First-Party Funnel Report

TrustedRouter records its metadata-only funnel internally and can compare
campaigns and creative cells through signup, first successful API call,
payment, and seven-day retained usage:

```bash
uv run python scripts/marketing_funnel_report.py \
  --source google \
  --campaign high_intent_search_20260725 \
  --days 30
```

Use `--format json` for analysis or dashboards. JSON reports include a
measurement-health decision, aggregate Google Ads spend when configured, and
the creative-level funnel. Add `--creative <utm_content>`
to inspect one creative cell, or `--landing <path>` to inspect one exact
destination. Reports retain the landing path as its own dimension and show
signup, activation, and purchase rates against engaged visitors. Revenue
remains integer microdollars until the final display conversion.

For Google reports, the command distinguishes a UTM-labeled visit from a real
Google Ads click. It counts only visits carrying `gclid`, `gbraid`, or `wbraid`
as eligible for server-side conversion delivery. Click persistence is reported
separately from click capture so missing identifiers and KMS permission issues
remain visible. The funnel uses first-party events only: it does not query Google
Ads for campaign data or spend. It reports spend, CAC, and ROAS as unavailable,
not zero, and does not recommend increasing Google ad spend.

Landing engagements from the isolated public service are written as native
Cloud Logging JSON with an explicit metadata allowlist. The report merges those
rows with conversion events from Axiom. The public service receives no Axiom
credential.

One `utm_content` value is one measurable creative cell. Multiple headlines
inside one responsive search ad share that cell, so create separately tagged
ads when headline-level downstream measurement is required.

For landing-page tests, keep campaign, keywords, bids, ad copy, geography, and
device settings identical. Change only the destination and use one stable
`utm_content` value per arm. This prevents a strong headline or a different
search term from being mistaken for a landing-page improvement.

## Initial Optimization Policy

Use `signup_completed` as a secondary early indicator while volume is low.
Optimize bidding toward activated users and credited purchases after each
action is verified as recording and has enough weekly volume to avoid unstable
conclusions. First-party attribution remains the source of truth for funnel and
revenue reporting.

## AI referral reporting

Run `uv run python scripts/marketing_funnel_report.py --ai-only --days 28`
(or add `--format json`) for first-touch AI acquisition cohorts by source and
landing page, with signups, API activation, purchases and retention. The default
seven-day conversion lag excludes the newest acquisition days. Use
`--cohort-lag-days 0` for recent traffic, with incomplete conversion outcomes.
The AI-only view disables Google Ads spend queries.

Exact known source tags/referrer hosts identify ChatGPT, Claude, Perplexity,
Gemini and Copilot; JSON rows and new attribution events include
`ai_referral_platform`. Historical rows with those source signals are classified
at report time. An explicit campaign tag takes precedence over the referrer.
Returning AI referrals update last touch without changing original acquisition.
First-touch cohort reports therefore do not count AI-assisted return visits as
new AI acquisitions. Known AI fetch agents are excluded from visitor attribution,
and GPC/DNT behavior is unchanged.

These are observed referral and conversion metrics, **not citation counts**.
Missing referrers remain unattributed; source tags are signals, not verified
platform identities. Google AI impressions remain a separate Search Console
metric. Neither this report nor crawler requests reveal the full set of private
ChatGPT or Claude answers. Measuring answer citations requires a separately
labelled, repeatable prompt sample with dated answers, source URLs and model/search
settings; API samples must not be presented as consumer-chat coverage.
