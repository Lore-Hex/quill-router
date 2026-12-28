# Public status and leaderboard evidence

## Status history

The canonical model check calls `trustedrouter/confidential` and
`trustedrouter/trusted` as customers do, without a provider pin or explicit
privacy override. Each alias needs a visible answer and a matching eligible
endpoint receipt. Three consecutive failed samples alert in Sentry under the
alias's own probe type (`confidential_alias_pong` or `trusted_alias_pong`).
These checks feed Model Inference, not regional deployment gates.

Monthly views read persisted `period=month` rollups for the current month and
the preceding 23 months. They retain the histogram buckets, so historical
percentiles are merged from observations, not averaged from other percentiles.
The public snapshot combines those records with 48 hours of hourly rollups and
the bounded live sample. No historical samples are invented or rewritten.

Monthly reads have a 5,000-row ceiling and reject a truncated result rather
than publishing partial history. Monitor cardinality before raising that limit.

## Monitoring visibility

`TR_SYNTHETIC_STATUS_PROBE_TYPES` declares transaction probes run by the separate
monitor plane. It does not enable probes or grant permissions. The GCP public
surface declares authorize, settle, fallback, Chat PONG and Responses PONG
without receiving their API key or billing token.

Declared probes remain visible without credentials. Missing fresh evidence
degrades the coverage banner; it does not fabricate requests or change the
router-core uptime denominator. Provider-only failures remain separate from
router-core availability.

## Leaderboard windows

`/leaderboard` defaults to the last 30 days. Use `?window=7d` for the weekly
view or `?window=24h` for recent performance. The rank column follows the
selected metric before filtering and paging. Latency ranks require 10 model
or 30 provider availability samples and 3 TTFT measurements. Throughput
ranks require 3 successful timed samples with at least 128 output tokens
each. Use actual output, not the request cap, divided by total elapsed
time including startup. Short replies are counted in measurement details
but do not affect sustained speed or completion times. A throughput observation never
supplies uptime or latency evidence. Probe schedules and budgets are unchanged.

One worker-only query groups records into disjoint age bands (0-1, 1-7,
7-30 days). It preserves all timings for exact medians, failures for attribution
and individual throughput calls. Apply the serving-generation cutoff before
grouping. Combine bands before calculating percentiles, never average medians.
The older bounded 24-hour read is still used for apps and as a labeled fallback.

The query has two threads, a 1 GiB memory ceiling, a 15-second execution limit
and throws on result overflow. Failure emits `leaderboard_evidence_build_failed`,
leaves prior historical snapshots to expire, and does not prevent publication
of status or the bounded recent sample. No web request scans historical rows.

Configuration-only routes are visible but unranked, with unknown availability
when there are no eligible attempts. Explicit model-validation errors are kept
separate from actual 429/5xx failures. Generic "service unavailable" text must
not reclassify provider downtime as a missing model. Reasoning-first families
get bounded completion headroom across hosts; no automatic retry hides failures.

## Rollout checks

1. Publish the committed public snapshot worker using the reviewed deployment
   helper. Its rollback gate requires fresh `leaderboard_evidence` and
   `leaderboard_month` snapshots from the new worker.
2. Roll out the public application and the separately scheduled probe image.
   A frontend-only rollout does not update probe request budgets.
3. Check monthly HTML and JSON for every month actually stored, plus histogram
   percentiles. Verify the status components without adding observer credentials.
4. Check the 24-hour, seven-day and 30-day pages separately, including sample counts,
   configuration-only rows, pagination, filters and mobile layout.
5. Check subsequent probe results. Retired models and provider account/region
   restrictions require explicit catalog or entitlement repairs; do not relabel
   them as successful probes or promise a zero error rate.
