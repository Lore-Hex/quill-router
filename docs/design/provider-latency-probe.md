# Design: Measured provider/model performance dataset

**Status:** Shipping (production-telemetry-first). This supersedes the original
"rotation probe" proposal — the key discovery during build was that we already
capture per-request performance data, so most of this is surfacing, not new
measurement.
**Updated:** 2026-06-04

## What this is

A measured-performance dataset across every provider and model TrustedRouter
routes to — p50/p95 **TTFT** (time to first token), **TTFB** (time to first
byte), throughput, uptime, and error rate — powering a public leaderboard,
per-model/provider pages, and (later) measured routing. Built on the data we
already collect; metadata only, never prompt/output content.

## Architecture (as built)

### Per-request capture (the spine)
Every production inference already writes a privacy-safe `ProviderBenchmarkSample`
(`storage_models.py`) from each generation **and** each provider error — no
tenant identifiers, no prompt/output. It carries `first_token_milliseconds`
(TTFT), `ttfb_milliseconds` (TTFB), `elapsed_milliseconds`, `status`,
`speed_tokens_per_second`, `error_type/status`, region, and an internal
`source` field (`organic` | `synthetic` | `synthetic_throughput`). Indexed in
Bigtable by provider and provider#model.

### Synthetic rotation probe (coverage + drift)
`provider_rotation_probe()` (`synthetic/probes.py`) is "just a synthetic user":
each monitor pass it picks a random provider then a random model among that
provider's prepaid **endpoints** (two-stage; iterates ENDPOINTS, not the
`prepaid_available` dedup flag, so supplemental models are covered), streams a
tiny `max_tokens=16` request, and measures real TTFB + TTFT. It pins
`provider.only`, never asserts content, and emits a `ProviderBenchmarkSample(source="synthetic")`
to `POST /internal/synthetic/benchmark` — deliberately separate from the
`/status` router-health SLO. Dark-launched behind `TR_SYNTHETIC_ROTATION_ENABLED`
(+ `TR_SYNTHETIC_ROTATION_PER_PASS`).

### Sustained throughput probe
`provider_throughput_probe()` measures output tokens per second over the whole
request, including startup. The isolated US job runs two concurrent text probes
every five minutes. Each asks for a nine-topic volunteer handbook targeting
roughly 1,000 tokens. Topic prompts avoid the extra planning and truncation
seen with a word count. Request at most 2,000 tokens. Use the actual reported
output even if a provider exceeds the request limit or finishes early.
There is no answer-length cutoff. Exclude empty and reasoning-only usage,
missing first-token observations and nonpositive elapsed times.
At 800 routes a sweep takes 33 h 20 min.
With a stable catalog each selected pair gets one turn, never a traffic bonus.
Keep provider and comparison anchors, then exact routes in the reviewed seven-day
non-synthetic usage evidence (presence, not volume). Fill the remaining fixed
slots with one host per model, reserving space for the other eligible comparison
hosts. Interleave those hosts one per model at a time, then put any deferred
first hosts at the front of the rotating inventory.
DeepSeek V4.1 Flash comparisons use 1214 instead of 1017. Keep separate
measurements for Fast, Ultrafast, US, Ultra, Ultra Chat and the two fine-tunes.
Older releases can still qualify through usage, breadth or rotation. The reviewed
Featherless comparisons apply to sustained measurements only, without
changing uptime or pricing probes. Alias utility, newness, provider speed and
price order the remaining alternatives.
The last 160 slots rotate through the remaining inventory so low-volume routes
below the evidence threshold are not permanently omitted. Task and image-output
models are not candidates. The budget test charges full token caps, both
partial edge sweeps and the most expensive possible incomplete tail.

The ordinary US/EU monitor jobs never run this long probe, so
slow streams cannot delay health, billing, fallback, TLS, or attestation checks.
The probe requires final provider usage, discards response bytes, and persists
only token counts, timing, route, finish reason, and calculated cost. These
samples use `source="synthetic_throughput"`. They cannot change uptime,
leaderboard TTFT, API drift, route-health alerts, or app usage. In the seven-day
snapshot, two valid sustained starts on one route can supply a separate median
to the picker if that route lacks ordinary first-token measurements.

For a one-time coverage check, use a single execution of the dedicated
throughput job with arguments `-m trusted_router.synthetic.throughput_sweep`
to preview the exact route and cost checksum. Only after reviewing the plan,
pass `--confirm <checksum>` on a second execution with a longer task timeout.
Never update the saved job or schedule. To verify a subset, repeat
`--route PROVIDER:MODEL` for each exact pair on both preview and confirmation.
Only routes in the scheduled sweep are eligible. Both passes use the same
routes (800 by default),
at most eight concurrent probes and one per provider. The worker rejects
duplicate tasks, task retries, changed plans and projections above $15.
Check recorded, accepted, paired and mismatched counts separately. Do not
repeat a partially completed run automatically.

### Aggregation + surfaces
`synthetic/leaderboard.py` aggregates organic and short synthetic samples for
availability/latency. When sustained samples exist for a route, their median
replaces the older end-to-end token-rate estimate. `source` is not surfaced
publicly. All pages remain behind short caches (no per-view store scan):
- **`/leaderboard`** — ranked providers + models by measured TTFT/TTFB/throughput/uptime.
- **`/models/{id}/performance`** — per-provider measured table for that model.
- **`/providers/{slug}`** — provider aggregate + per-model table.

### API-drift detection
`synthetic/drift.py` + `scripts/detect_provider_drift.py`: compares a recent
window vs a committed baseline and flags error spikes, new error shapes (a model
404ing = deprecation signal), and TTFT regressions. `--check` exits non-zero for
alerting; `--update-baseline` regenerates the committed baseline.

### Cited external benchmark scores
Separate from measured latency: `benchmark_scores.py` + `data/benchmark_scores.json`
show vendor/paper benchmark scores (SWE-bench, MMLU, …) on `/models/{id}/benchmarks`,
where OpenRouter's tab shows none-cited. Strict rule: a score renders only with a
real `source_url` + class A/B; ToS-restricted aggregators (Artificial Analysis,
LMArena, LiveBench) are link-only.

## Privacy
`ProviderBenchmarkSample` is tenant-free by construction; aggregates go to
provider/model only. Probe content is "reply exactly PONG". No content is ever
read by the probe or proxy. Consistent with the "0 prompt/output logs" promise.

## Cost
The short random probe remains mostly `max_tokens=16`. The sustained set runs
in its own Cloud Run Job with a 512-token cap and one US request per two-minute
invocation. A deterministic CI test prices all 200 selected routes at their
full cap and enforces a reviewed $75/month upstream-token ceiling; the July
2026 catalog projects about $52/month. The single small Cloud Run task adds a
minor compute charge independent of provider token spend.

## Shipped in
PRs #34 (probe + TTFB/source), #35 (drift), #36 (aggregation), #37 (/leaderboard),
#38 (cited benchmark scores), #39 (measured model/provider pages).

## Not yet done / deferred
- Weekly **measured routing** snapshot replacing the static `_THROUGHPUT_RANK`
  (committed JSON, regenerated weekly; static fallback for low-sample entries).
- **`/apps`** usage leaderboard — needs a tenant-free app-usage pipeline
  (self-reported `X-Title` apps only); empty until callers send attribution.
- Automated ingestion of open benchmark feeds (Aider Polyglot YAML, BFCL,
  MMLU-Pro) to broaden cited-score coverage beyond the curated vendor spine.
