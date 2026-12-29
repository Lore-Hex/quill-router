# PayPal top-up refusals

For operators with read access to production GCP Cloud Logging. Run from the
repository root with the approved read-only gcloud profile. No payment, provider
or database access is required. Only aggregate results are printed.

```sh
# Rolling seven days, including buyers who may still return
uv run python -m scripts.paypal_rejection_report --days 7
# Seven days of refusals with a full week of follow-up
uv run python -m scripts.paypal_rejection_report --days 7 --end-days-ago 7
```

The UTC refusal window is start-inclusive and end-exclusive. Follow-up includes
events through the time of the query. The report limits lookback to 30 days and
refuses to report a truncated log query. This covers the production GCP control
plane only. Other clouds have independent billing. It is **not** a ledger.

* Check `coverage_warning` first. Compare existing guard warnings with the new
  structured guard refusal count. Prechecks (disposable billing email, abuse
  pause) are additional attempts with no old guard warning. Before deployment
  only the warnings existed. Missing dimensions cannot be backfilled. Logs can
  arrive late or be lost. Recheck near a rollout or an ingestion delay.
* `attempts` includes retries. Only refusals of PayPal checkout or capture by
  local billing policy count, not observations, malformed orders, provider
  declines or outages. Credit USD is the requested balance; gross USD includes
  processing fees. Totals sum known values only. An early capture refusal may
  have no amount: the service never fetches a blocked order just for reporting.
* `by_enforced_reason_overlapping` counts each attempt under **each** rule that
  blocked it. Do not sum these buckets. The first rule combinations instead
  partition identified users by everything blocking their first attempt.
  The first-request total is less sensitive to repeated clicks, not lost revenue.
* A user is the checkout's TR billing identity (for API credentials, the existing
  key creator or owner attribution). Capture uses the initiating user from the
  verified workspace order, otherwise the authenticated capture principal.
  Unknown users do not enter cohorts. The report groups by purpose-specific
  SHA-256 fingerprints, never email or PayPal buyer identity.
* For each user's first refusal, look for their first **credited** manual Stripe
  card top-up in that same workspace within seven days. Require a new checkout
  and actual card evidence from the matching successful charge or a card-only
  Checkout session. Multiple offered methods alone do not count. Webhook order
  does not matter. Auto-refills, setup, gifts, ACH and crypto do not count.
  A user with an unresolved rail or a later PayPal credit may also pay by card.
* Divide `full_7d_card_users` by `full_7d_users` only for cohorts with complete
  coverage and a nonzero denominator. The 24-hour and seven-day running counts
  include recent buyers. Subsequent credits measure observed behavior, not
  causation, profitability, spendability of held credits or absence of a later
  chargeback. Compare mature dispute outcomes separately before changing rules.

## Interpreting amount-cap refusals

For workspaces still subject to a cap, the default is $25 in credits before
fees. A workspace with a successful, credited non-gift payment at least 30 days
old and no dispute, refund or abuse history can add up to $50 per payment. The
exception requires both the payment and its recorded fact to be old enough.
Missing credit evidence, unavailable history or more than 100 events leave the
base cap in place. An explicit non-default cap takes precedence.

The amount exception does not make a workspace established or waive first
payment, phone, payer or velocity checks. Checkout and capture both enforce it.
An amount-only refusal still counts as an attempt; the console preselects the
allowed amount and PayPal for a new, buyer-confirmed checkout. Look at subsequent
PayPal credits as well as card credits before treating blocked dollars as lost.
