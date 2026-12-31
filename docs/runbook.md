# TrustedRouter Operator Runbook

Keyed by symptom → action. When a customer reports something or a synthetic
monitor pages, find the matching section and follow the steps. Every entry
came from a real incident; the linked commits are the receipts.

Index:
- [Ship a critical fix to the GCP control plane](design/ci-deploy-latency.md#emergency-gcp-control-plane-release)
- [Router-core four-nines page fires](#router-core-page)
- [Drain or disable one gateway region](#region-drain)
- [Spanner or ClickHouse is degraded](#storage-degraded)
- [Provider returns 502 "provider error" via the gateway](#provider-502)
- [Provider returns sustained 429 "rate limit exceeded"](#provider-429)
- [Provider returns 401 "Invalid API key" via the gateway](#provider-401)
- [Smoke test for a provider returns "gateway authorization failed" 400](#gateway-auth-400)
- [GCP enclave deploy keeps auto-rolling back europe-west4](#eu-rollback)
- [GCP enclave deploy fails with "unrecognized arguments: --min-ready"](#min-ready)
- [Hourly price bot commits but TR catalog stays stale](#bot-doesnt-deploy)
- [Production deployment mutex](#deployment-mutex)
- [Canary-cloud bake ladder](#cloud-bake-ladder)
- [Status page shows a region "down" but the region is actually healthy](#stale-status)
- [`refresh.py` reports "too_many_failures" locally](#local-refresh-fails)
- [A provider serves a model but TR's `/v1/models` doesn't list it](#missing-model)
- [Adding a brand-new provider to TR](#new-provider)
- [Adding a model to an existing provider](#new-model)
- [Preview and enable route retirement notices](#retirement-notices)
- [Rotating a provider API key](#rotate-key)
- [Spinning up Phala / RedPill again after a key issue](#phala-revive)
- [Settle outbox: flip, verify, monitor, roll back](#settle-outbox)
- [Credit ledger operations (single typed book)](#credit-ledger)
- [Sentry "Aborted ... deadlock/wounded" burst on gateway authorize](#authorize-deadlock-burst)
- [One workspace 503s "Workspace billing is paused" (interrupted reshard)](#reshard-interrupted)
- [DNS-vendor-split symptoms (Cloudflare vs Cloud DNS)](#dns-vendor-split)
- [Adding a cloud (and when it is allowed to be called done)](#adding-a-cloud)
- [Authorize-time billing-pause gate](#billing-pause-gate)
- [Pool (the token auction): first run, going live, stopping](#pool)

---

## <a id="retirement-notices"></a>Preview and enable route retirement notices

`TR_RETIREMENT_NOTICES_MODE` defaults to `off` in application settings;
production `scripts/deploy/rollout.sh` sets it to `preview`. The
control/combined service runs an in-process loop: an initial pass after 5 to
30 seconds, then one in every UTC hour at the instance's own time in it (1 to
15 minutes past, drawn when it starts). A pass that runs past that time in the
next hour is followed at once, so an instance misses an hour only when one of
its passes, or a wakeup, runs until that hour has ended; the other instances
still pass in it. No additional cron or public route is needed.
Every instance runs that loop, so each pass claims the current UTC hour (per
mode and set of due routes) before it reads analytics, and one instance
discovers in each hour. The pass that holds the hour retries itself if it
fails, a minute apart, three attempts in all. Each route's read that
succeeded is kept for the pass's retries, so a retry reads only the routes not
yet read, and claims and sends only once every route has been read, as of when
the retry began (measured from the pass's own time): a notice whose window has
closed by then is not sent. Notices it claimed stay claimed, so nothing is sent
twice. In a rollout, a revision
that knows of other routes discovers once more in the same hour, and a
discovery still running when the next hour begins can overlap the next one.
Discovery reads what operational analytics holds, which takes in use
asynchronously, from whichever ClickHouse replica answers the read
(`clickhouse_endpoints.py`), which can be behind the others. A workspace is
told when its use of the route is on the replica that answers an hour's
discovery, that pass completes (its sends included), and that hour is before
the notices stop, an hour before the cutover. Use not yet on the replica that
answers the last discovery before they stop is not told: a first use in the
last hour or so before then, or one held up in ingestion or replication. A pass whose process ends before it completes,
or whose three attempts fail, leaves the next hour to try, which in the last
hour before the notices stop is too late. Discovery at every start would catch some of
that, but that is what overloaded ClickHouse. Discovery reads 30 days of use plus two hours, so an hour
whose attempts all failed leaves the next one to try again without losing the
oldest use. In preview
mode a pass after the day's preview was sent reads nothing. The claims below
keep every notice and the daily preview to one
(`services/retirement_notices.py`).

Preview sends one summary per UTC day to
`TR_RETIREMENT_NOTICES_PREVIEW_EMAIL` (bound from Secret Manager
`trustedrouter-retirement-notices-preview-email` in the rollout), or logs it when the address is unset. It lists workspace IDs,
eligible recipient counts, models, UTC cutovers and impact; it contains no
customer addresses or workspace names. The daily report uses the existing
durable event replay guard, so concurrent replicas do not each email a report.
Customer notice claims are untouched. After Joseph reviews the preview,
change the checked-in mode to `send` through the normal release workflow.

The worker queries the existing operational ClickHouse activity table for
each exact provider/model pair in `[run time - 30 days - 2 hours, run time)`. It considers
cutovers between one hour and 45 days away, inclusive; past retirements never
produce catch-up mail. It delivers one grouped message per eligible owner or
admin per workspace. Deleted workspaces, foreign-plane shadows, unverified,
disabled or suspended users and local email blocks are excluded. The local
block list is fed by SES bounce/complaint notifications; SES itself drops sends
to addresses on its account-level suppression list.

Impact applies all known retirements up to each cutover to today's available
catalog routes and uses the router's own confidential/ZDR checks. Hourly
manifest refresh deadlines are freshness checks, not retirement announcements.
Other future catalog changes cannot be predicted. Remaining BYOK routes are
identified as requiring a provider key, and provider restrictions are called
out. Lifecycle entries can optionally name `replacement_model_ids`; a named
replacement is advice, never an automatic model substitution. Notices link to
`/models` and explain the workspace's recent route usage.

The durable `retirement_notice` entity is keyed by workspace ID and records
claimed provider/UTC-cutover IDs and claim times. A provider's same cutover is
one retirement even if its model list or replacement advice is edited. The
batch commits before SES, as activation reminders do. Claims never expire:
retries and concurrent replicas cannot resend, including after a partial or
failed send. Consequently, a crash after claiming can lose delivery; inspect
`retirement_notice.send_failed` and `retirement_notice.pass_completed` rather
than deleting claims to retry blindly. No billing-path changes or database
migration are required. Each cloud uses its own existing store and analytics.

## <a id="router-core-page"></a>Router-core four-nines page fires

Scope first: router-core means attested TLS reachability, API key validation,
gateway authorization, route-candidate fallback, and durable settle/refund. It
does not include marketing pages, dashboard UX, docs, trust page, or a single
upstream provider outage when fallback remains available.

Immediate triage:
1. Open `https://status.trustedrouter.com/status.json` and inspect
   `data.slo_classes.router_core`. Do not use `overall_status` from an old
   cached page if the JSON is fresher.
2. Identify whether the bad class is `tls_health`, `attestation_nonce`,
   `gateway_authorize_settle`, or `provider_fallback`.
3. Smoke the regional host directly:
   ```bash
   TR_SMOKE_BASE_URL=https://api-<region>.quillrouter.com/v1 \
     uv run python scripts/smoke_e2e.py
   ```
4. If only one region fails, drain it and let SDK/global failover carry
   traffic. If every region fails, treat it as a global prompt-path incident.
5. Never route prompt traffic to a non-attested fallback. A hard 503 is better
   than silently dropping the trust guarantee.

Paging thresholds:
- 5m or 1h router-core burn rate >= 14.4x: page immediately.
- 6h burn rate >= 6x: page during waking hours unless customer impact is
  visible.
- 24h burn rate >= 3x: create an incident review item.

## <a id="region-drain"></a>Drain or disable one gateway region

Use this when a region-specific enclave deploy, regional provider key, or local
network path is failing while at least two other attested regions are healthy.

1. Confirm the region is failing with direct regional smoke.
2. Remove or downweight the region in Cloudflare DNS-only load balancing. Do
   not enable orange-cloud proxying for the prompt path.
3. Keep the regional hostname published for debugging, but stop sending
   convenience/global traffic to it.
4. Verify SDK failover by forcing a request to fail against the bad region and
   observing retry to a healthy region.
5. Roll back or redeploy the bad regional revision only after the other regions
   are stable.

Provider emergency disable:
1. Disable the provider route in the catalog or provider capability config.
2. Confirm `trustedrouter/auto`, `trustedrouter/cheap`, and
   `trustedrouter/monitor` still have at least three independent candidates if
   they are advertised as high availability.
3. Watch the affected provider row on `/status` and `/leaderboard`, not
   `router_core`, for the remaining provider impact.

## <a id="storage-degraded"></a>Spanner or ClickHouse is degraded

Spanner remains the source of truth for billing and settlement. Content-free
activity and status analytics are delivered from a durable Spanner outbox to
replicated ClickHouse. Bigtable is only a temporary migration mirror and is not
part of the `spanner-clickhouse` runtime.

Spanner degraded:
1. Every prepaid authorization reserves credit in Spanner; there is no regional
   lease fallback. If holds cannot be made safely, fail closed for prepaid
   requests rather than granting unlimited credit.
2. BYOK requests may continue only if they do not require prepaid credit holds
   and their key-limit holds still succeed.
3. After recovery, reconcile reservations and stuck authorizations.

ClickHouse degraded:
1. Keep inference and Spanner settlement alive. Never make ClickHouse part of
   the synchronous prompt or billing path.
2. Check `tr_operational_analytics_outbox` and `tr_analytics_outbox` oldest-row
   lag. The drainer must catch up before either queue's retention window. The
   first of those is published without credentials as `analytics.drain_lag_seconds`
   in every cloud's `/status.json`; `PYTHONPATH=src python3 -m
   clickhouse.check_fleet_analytics_freshness` reads it for the whole fleet.
   A `not_configured` reason means that deployment has no outbox wired at all,
   which is a different problem from a stopped drain. A `poller_stale` reason
   (Spanner only) means the control plane has no recent heartbeat from
   `tr-clickhouse-operational-ingest.service`: the plane reads the poller's
   published head instead of scanning the outbox, and reports it unobserved
   rather than guessing. "Recent" is the row's Spanner commit time within
   180 s, so the page shows a dead poller within 180 s plus its own 60 s
   analytics cache. A ClickHouse insert outage surfaces the same way: the
   drain raises before the heartbeat is published and the unit crash-loops
   under `Restart=always`, so read `journalctl -u
   tr-clickhouse-operational-ingest` before blaming the poller's Spanner
   access. It is also what a control plane deployed BEFORE the VM poller
   reports: deploy `scripts/deploy/clickhouse_live_ingestion.sh` first,
   confirm `SELECT body FROM tr_operational_outbox_heartbeat WHERE
   id='spanner-poller'` (or, from an older poller, the legacy `tr_entities`
   row with `kind='operational_outbox_heartbeat'`) returns a row, then the
   control plane. The control plane judges whichever of the two rows was
   committed more recently.
3. Check all three ClickHouse replicas, disk capacity, and Keeper delay.
4. Start `tr-clickhouse-operational-ingest.service`, then run
   `clickhouse.verify_spanner_delivery` and confirm no missing or mismatched
   generation rows.
5. Verify `/activity`, `/status`, `/leaderboard`, and provider rollups recover.

---

## <a id="provider-502"></a>Provider returns 502 "provider error" via the gateway

`{"error":{"message":"provider error","status":502}}` from `api.quillrouter.com`.

**First check**: the enclave logs surface the real upstream error. From a
machine with `gcloud` auth:

```bash
gcloud --account=tr-deploy@quill-cloud-proxy.iam.gserviceaccount.com \
  logging read \
  'resource.type="gce_instance" AND logName=~"confidential-space" AND jsonPayload.MESSAGE=~"chat_collect_failed"' \
  --limit=10 --project=quill-cloud-proxy --freshness=5m \
  --format='value(timestamp,jsonPayload.MESSAGE)'
```

Common upstream patterns and their fix sections:
- `http 401: ...Invalid API key` → [Provider 401](#provider-401)
- `http 429: ...Rate limit exceeded` → [Provider 429](#provider-429)
- `http 400: failed to find the model: <bare>` → enclave is stripping the
  author prefix; the provider expects a different native id. See
  `enclave-go/internal/llm/byok.go::directModelID` + the per-provider map
  (`parasailModelMap`, `gmiModelMap`, etc.). Pattern shipped in
  `f8823e8` (gemma-4) and `9471ab5` (comprehensive audit).
- `http 404: <provider's "model not found" JSON>` → same as above.

If you see a 200 outcome interleaved with the 502s in the logs, it's a
provider capacity issue (transient 429s, retry tail). Don't change code;
monitor.

---

## <a id="provider-429"></a>Provider returns sustained 429 "rate limit exceeded"

Upstream capacity issue, not a TR bug. Pattern observed for:
- Parasail's gemma-4-31b-it (2026-05-11 onwards)
- Phala's deepseek-v3.2 (intermittent 2026-05-13)

Options in order of preference:
1. Wait — most are minute-scale capacity blips.
2. If sustained > 1 hour, email the provider (the contacts in
   `scripts/deploy/secrets.sh` comments are stale; check Slack/email).
3. If the model has another provider available, TR's auto-router will
   pick a healthy alternative. Customers pinning `provider.only=[X]`
   will see the 429 surface — that's by design.

Do NOT add retry-on-429 to the enclave. Upstream 429s mean "back off";
we honor them.

---

## <a id="provider-401"></a>Provider returns 401 "Invalid API key" via the gateway

The enclave fetched a key from Secret Manager at boot and that key is
rejected by the upstream.

Steps:
1. Confirm the secret name in `tools/deploy-gcp-mig.sh` (search for
   `QUILL_<PROVIDER>_SECRET`).
2. Pull the live value and try a direct curl:
   ```bash
   KEY=$(gcloud --account=tr-deploy@quill-cloud-proxy.iam.gserviceaccount.com \
     secrets versions access latest \
     --secret=trustedrouter-<provider>-api-key \
     --project=quill-cloud-proxy)
   curl -sS https://<provider-host>/v1/chat/completions \
     -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
     -d '{"model":"<known-good>","messages":[{"role":"user","content":"hi"}],"max_tokens":4}'
   unset KEY
   ```
3. If the curl also 401s, the key in Secret Manager is wrong:
   - Get a fresh key from the provider's dashboard.
   - Add it to `~/.quill_cloud_keys.private` under the appropriate var name.
   - Run `bash scripts/deploy/secrets.sh` to push to GCP Secret Manager.
   - Redeploy the enclave (next bot run or manual workflow dispatch).
4. If the curl 200s but the gateway 401s, the enclave is using an OLDER
   value (it caches at boot). The next enclave deploy picks up the
   rotated key. Manually trigger one if urgent.

If the 401 surfaces with a *correct-looking* key, consider whether the
provider has tier-scoped keys. Phala did this on 2026-05-13: their
catalog-read tier works for `/v1/models` but chat-completions needs a
separate confidential-AI key from `cloud.phala.com`. See
[Phala revive](#phala-revive).

---

## <a id="gateway-auth-400"></a>Smoke test for a provider returns "gateway authorization failed" 400

`{"error":{"message":"gateway authorization failed","status":400}}` from
`api.quillrouter.com`. The TR catalog has NO endpoint for
`<model>@<provider>/prepaid` — the route doesn't exist before the request
even reaches the enclave.

Root cause: `scripts/pricing/providers/<provider>.py` didn't price the
model, so `scripts/pricing/refresh.py` dropped its endpoint from the
snapshot. Pattern observed 2026-05-13 for Phala with only 3 endpoints
priced out of ~20 the provider actually serves.

Fix:
1. Confirm the provider's `/v1/models` lists the model and what its
   native id is.
2. Add the native id to `_NATIVE_TO_OR_ID` in
   `scripts/pricing/providers/<provider>.py`.
3. Ensure the upstream returns pricing in the `/v1/models` response (most
   do; if not, the scraper needs a static `_RATES_USD_PER_M` like
   `parasail.py`).
4. Push the scraper change. The hourly bot picks up the new model on
   its next run; `deploy.yml` auto-rolls within ~20 min thanks to the
   workflow_dispatch fan-out (`65ceb7c`).
5. Verify via gateway smoke after deploy.

Also confirm the enclave's `<provider>ModelMap` in
`enclave-go/internal/llm/byok.go` has the right OR-canonical →
provider-native mapping. Without it, the strip-author fallback sends
the wrong id and the upstream 4xx's.

---

## <a id="eu-rollback"></a>GCP enclave deploy keeps auto-rolling back europe-west4

Should not happen after `7b735e8` (2026-05-12). If it does:

1. Check whether the deploy used the old workflow (cross-region final
   watchdog) or the new one (per-region post-stable canary). Inspect
   `gh run view <run_id> --log | grep -E "watchdog|wait-until --stable"`.
2. The new pattern is: roll → `wait-until --stable` → 3-min canary →
   per-region rollback if canary fails. If the workflow is missing
   the `wait-until` step, someone reverted `7b735e8`.

Historical context: the root cause was timing — the cross-region final
watchdog overlapped eu's drain phase by construction because us deploys
first. Per-region post-stable canary eliminates the overlap.

---

## <a id="min-ready"></a>GCP enclave deploy fails with "unrecognized arguments: --min-ready"

Means someone re-added `--min-ready=120s` to a `rolling-action replace`
call. That flag is INVALID on the `replace` subcommand (only valid on
`start-update`). Revert per `2071a92`.

The TLS-readiness gap that `--min-ready` was trying to close is already
absorbed by the `wait-until --stable` step in the workflow.

---

## <a id="bot-doesnt-deploy"></a>Hourly price bot commits but TR catalog stays stale

A bot commit on `main` with no `deploy.yml` run of its own is normal for a
few hours. A snapshot push starts no deploy: the snapshot lives under `src/`,
so the next rollout of `main` ships it. The refresh job's last step, "Deploy a
price snapshot no rollout has carried", runs
`scripts/deploy/price_snapshot_deploy.py` on every hourly run and dispatches
`deploy.yml` with `track_main=true` once the oldest undelivered snapshot has
waited four hours (counted from its commit's committer date) and no deploy run
carries it. The dispatch therefore comes at the first refresh run that reaches
its last step after those four hours. (From `65ceb7c`, 2026-05-13,
until this rule, every snapshot push dispatched a rollout of its own.)

The check reads GitHub's plain listing of the 300 newest deploy runs and picks
the rows itself: filtered listings (`--branch`, `--status`, `--commit`) lagged
or came back empty for half an hour on 2026-12-30. The step fails when that
listing stays empty for a minute, has a row the check cannot read, or shows no
delivered rollout. The prices already published stand, and the next refresh
asks again.

**Protective snapshots skip the four hours.** When the route history
(`src/trusted_router/data/model_changes.jsonl`) gained, beyond the delivered
release, a net removal of an endpoint or model (how a `routable: false` hold
of any reason, or a dropped endpoint, shows up) or a retirement whose
effective time has passed, the check dispatches on the first refresh run that
reaches its last step, usually the run that published the hold. A snapshot
that mixes a hold with price changes or new routes counts as protective;
price-only snapshots, additions and re-admissions keep the four-hour rule, as
does a range the check cannot classify (the compare omitted the history's
patch). The fast path dispatches only when no deploy run of main's head
exists (one dispatch per head still holds), no `deploy.yml` run on main is in
flight (later protective snapshots coalesce into the next rollout instead of
queueing a storm), and main's head has a green `ci.yml` run, the one
`gate-on-ci` reads. The deploy's own CI gate, mutex, FIFO leases and bake
rules are unchanged. Expected hold-to-live: about one rollout (1 to 1.5 h)
after the hold reaches main, or one more rollout when another deploy is
already in flight, instead of 3 to 7 h. Its `wait` lines say which condition
held it (`coalesces into the next rollout`, `already had its one automatic
deploy`, `no dispatch before CI is green`).

If the deployed catalog stays stale for longer than that:
1. Read that step's log in the latest `refresh-prices.yml` run. It prints the
   decision and the reason. `wait` names what the snapshot waits for: it is
   younger than the limit and not protective, or a deploy run that has not
   completed carries it, or (protective) one of the fast path's conditions.
   `dispatch` is followed by the `dispatched deploy.yml for a waiting
   snapshot` log line.
2. A failed step whose log says `stuck` means the snapshot is past the limit,
   no unfinished deploy run carries it, and every deploy run of main's head
   completed without becoming the delivered release (usually it failed or
   someone cancelled it). The check dispatches once per main head, so it
   starts no second rollout and fails every hour instead, which the
   `deploy_dispatch` alert reports. Read that deploy run, then use the
   fallback below. It also clears when a new commit lands on main: the new
   head has no deploy run, so the check waits for its push run or dispatches.
3. A failed step whose log says `unknown` means the check could not read an
   answer from GitHub and decided nothing; the next hourly run asks again.
4. A failed step after a `dispatch` decision means the `gh workflow run`
   call itself failed. If that repeats, inspect the workflow's
   `permissions:` block (`actions: write`).

Fallback: manually dispatch with `gh workflow run deploy.yml -R Lore-Hex/quill-router`.

The reason for the workaround: GHA's loop-prevention says commits
pushed by `GITHUB_TOKEN` don't trigger `push:` events. `workflow_dispatch`
events from `GITHUB_TOKEN` DO fire workflows — that's the exception
we exploit.

---

## <a id="deployment-mutex"></a>Production deployment mutex

The GCP control-plane deploy workflow, direct `rollout.sh` runs, manual
`staged_traffic.sh` traffic shifts, and the AWS and Azure control-plane scripts
share one generation-fenced lock object in GCS. This is a fleet-wide,
one-cloud-at-a-time guard: a GCP, AWS, or Azure control-plane rollout blocks the
other two until it releases the object. The `cloud` field is holder metadata,
not a separate lock namespace; creating one object per cloud would permit the
overlap this guard exists to prevent.

Manual AWS and Azure operators must have an authenticated `gcloud` CLI with
object access to `tr-deploy-mutex-quill-cloud-proxy` in addition to their
cloud's own CLI credentials. `TR_DEPLOY_MUTEX_CLOUD` accepts `gcp`, `aws`, or
`azure` and defaults to `gcp`; the AWS and Azure control-plane scripts set it
themselves. Inspect the current metadata-only holder record, including its
cloud, without changing it:

```bash
bash scripts/deploy/deploy_mutex.sh status
```

Workflows that wait for a lease (`TR_DEPLOY_WAIT_SECONDS` above 0) queue in the
same journal and are admitted first come, first served across quill-router and
quill-cloud-proxy ([design](design/deploy-fifo-admission.md)). `status` shows
the `queue` list (tickets shortened). A silent waiter is skipped, not deleted;
waiters are removed only when their owner run has completed, another waiter has
watched them stay silent for 15 minutes, or their deadline passed a day ago, so
a stuck waiter never needs manual cleanup. A damaged queue entry is ignored and
never blocks a lease check, release or recovery. A queue ticket is not a
reservation and never needs recovery.

For a retained reservation, follow the [coordinator recovery procedure](design/two-cloud-rollouts.md#recovery).
Verify the exact owner has stopped, outstanding cloud operations have completed,
and cloud health has been checked before explicit recovery. Do not delete the
coordinator object or rely on elapsed time to release it.

In deploy workflow status, **deployed** now means the primary is live: all four
regional revisions are warm, and `us-central1` has completed its 10/50/100 ramp
and unchanged three-minute canary (normally about nine minutes). The
`rollout-secondaries` follow-on job imports the same generation fence, keeps the
same lock held while the three secondary ramps, the synthetic-monitor job
deploy, and the opt-in trust-job re-image converge. Thus another cloud's rollout
cannot interleave in the middle of GCP convergence.
`verify-cloud-complete` still gates full-cloud convergence after the follow-on.
The public-surface companion starts only after the locked convergence job
finishes and also runs **inside** the gcp reservation: it imports the same
fence and `public_surface.sh` asserts it. `finalize-cloud` runs after all of them
and releases the lease when they succeeded, or for the few early stops its script
lists. After any other failure, even one before the rollout, it keeps the
reservation, and the queue stays blocked until someone recovers it (above). The
companion cannot move outside the lease, because it switches live traffic on the
service behind `trustedrouter.com`
([why](design/per-component-leases.md#the-public-surface-step)).

### Holding regional traffic during an incident

`TR_DEPLOY_HOLD_REGIONS` is a repository variable that prevents the deploy
workflow from targeting selected Cloud Run regions with `update-traffic`.
No-traffic revision warms may still run, but a held region keeps its current
serving traffic. Set a comma-separated list (or `all`) before dispatching or
allowing a queued deploy to start:

```bash
gh variable set TR_DEPLOY_HOLD_REGIONS \
  --repo Lore-Hex/quill-router \
  --body "us-east4,europe-west4"
```

The variable is read independently at job start by both `deploy` and
`rollout-secondaries`. Changing it does not alter an already-running job's
environment: cancel an in-flight workflow if that job has started ramping, then
re-pin traffic as needed. Held secondary regions are reported in the ramp
summary; the synthetic-monitor and trust-job deploys, public-surface companion,
and full-cloud verification continue to run.

Clear the control after the incident:

```bash
gh variable delete TR_DEPLOY_HOLD_REGIONS --repo Lore-Hex/quill-router
```

---

## <a id="cloud-bake-ladder"></a>Canary-cloud bake ladder

The fleet is intentionally allowed to run different commits for days. Any one
cloud may receive a fresh commit quickly for production testing, but fresh code
must never be serving everywhere at once. When one cloud receives fresh code,
at least one *other* cloud must keep serving a commit that is 24 hours old or
older. That trailing cloud is the lifeboat. Promoting the candidate to a second
cloud is allowed only after the candidate has been present in first-parent
`origin/main` history for at least 24 hours and its code line has already
carried production traffic on one known cloud. Commit age is printed for
context but is not authority because an operator can backdate it.

`scripts/deploy/cloud_bake_gate.sh` enforces this rule after the fleet mutex is
acquired and before AWS or Azure makes its first mutation. The default bake is
24 hours; `TR_CLOUD_BAKE_HOURS` accepts an integer from 1 through 720. Both
modes also require `https://trustedrouter.com/status.json` to report
`overall_status=up`.

To test fresh code on Azure now, use canary mode:

```bash
TR_CLOUD_DEPLOY_MODE=canary \
  bash scripts/deploy/azure_control_plane.sh
```

Canary mode has no candidate-age requirement. It prints every cloud's serving
commit and age before choosing a lifeboat. A typical table looks like:

```text
cloud  serving_sha  age_hours  classification
gcp    9ac7812      1h         fresh-exempt (gcp auto-deploys; ineligible as lifeboat)
azure  7b42d10      50h        baked-target
aws    6e211aa      96h        LIFEBOAT
```

The target cloud is never allowed to count as its own lifeboat. GCP cannot be a
lifeboat either: every merge auto-deploys there without this fleet gate, so a
routine merge could revoke that safety copy minutes later. The lifeboat must be
a gated cloud, AWS or Azure. An `UNKNOWN` row means the cloud CLI failed or its
short SHA could not be resolved after `git fetch --quiet origin main`; unknown
clouds cannot be lifeboats.

After the candidate has baked, promote it to another cloud with the default
mode (no mode variable is needed):

```bash
bash scripts/deploy/aws_eu_control_plane.sh
```

Promote mode requires the checkout's `HEAD` to be an ancestor of the newest
first-parent `origin/main` commit old enough to satisfy the bake threshold, and
also an ancestor of at least one known currently serving cloud commit. The
first check proves when the candidate was merged; the second proves its code
line actually carried traffic and has not been reverted. Lineage containment
is deliberately the traffic definition: a commit included in a deployed batch
counts as baked with that batch even if that individual commit never served
alone.

Break glass only with a non-empty incident reason. The gate still performs and
prints every real check before it proceeds, so the reason and the unsafe state
remain visible in the operator log:

```bash
TR_CLOUD_BAKE_OVERRIDE="INC-742: restore Azure after regional outage" \
  bash scripts/deploy/azure_control_plane.sh
```

An empty `TR_CLOUD_BAKE_OVERRIDE` does nothing. GCP does not call this gate:
each merge auto-deploys through GCP's staged regional rollout, so GCP is usually
the freshest cloud and is never eligible as the canary lifeboat. AWS or Azure
must be left trailing as the gated lifeboat, and operators run this gate when
moving that commit onto another cloud.

---

## <a id="stale-status"></a>Status page shows a region "down" but the region is actually healthy

`https://trustedrouter.com/status.json` shows `effective_status: down`
for a region but smoke tests against `api-<region>.quillrouter.com`
succeed.

Most likely a synthetic monitor problem, not a TR problem.

1. Check `scripts/deploy/synthetic.sh` deployed a Cloud Run Job per
   `TR_SYNTHETIC_MONITOR_REGIONS` entry (default `us-central1,europe-west4`).
   That is NOT one job per `TR_REGIONS` entry: every monitor job probes every
   gateway region in `TR_REGIONS`, so a gateway-only region such as `us-west1`
   is probed from those monitors and has no job of its own. The monitors run
   on Cloud Scheduler (cron `*/3 * * * *`).
2. Look at the monitor's logs:
   ```bash
   gcloud run jobs executions list \
     --job=trusted-router-synthetic-<monitor-region> \
     --region=<monitor-region> --project=quill-cloud-proxy --limit=3
   ```
3. If executions are failing, the monitor's API key (`TR_SYNTHETIC_MONITOR_API_KEY`)
   may have rotated. Check the env var on the job and the secret in
   Secret Manager.

Per-region probe spec: `attestation_nonce`, `openai_sdk_pong`,
`tls_health`, plus `responses_pong` from the primary region. Source:
`src/trusted_router/synthetic/probes.py`.

---

## <a id="local-refresh-fails"></a>`refresh.py` reports "too_many_failures" locally

`pricing.refresh.too_many_failures count=N limit=2 failures=[(provider, "401 Unauthorized")...]`

Means the local shell didn't export the provider API key envs that
the scrapers need. The CI bot pulls them from Secret Manager; locally
you need to export them from `~/.quill_cloud_keys.private` first:

```bash
set -a
source <(grep -E '^(TOGETHER|PARASAIL|LIGHTNING|GMI|DEEPINFRA|PHALA_CONFIDENTIAL)_API_KEY=' ~/.quill_cloud_keys.private)
set +a
cd /Users/jperla/claude/quill-router
uv run python -m scripts.pricing.refresh
```

Don't commit refresh.py output from a local run — the bot does it
hourly with the full key set.

---

## <a id="missing-model"></a>A provider serves a model but TR's `/v1/models` doesn't list it

The OR snapshot doesn't have an endpoint for `<model>@<provider>`. Two
possible causes:

1. **OR's `/endpoints` feed doesn't list the provider for that model.**
   Many newer providers (Parasail, Lightning, GMI, DeepInfra) aren't
   always in OR's endpoint listings. Fix: ensure the provider is in
   `scripts/ingest_openrouter_catalog.py::PROVIDER_NAME_TO_SLUG` AND
   `scripts/pricing/providers/<provider>.py` lists the OR-canonical
   id in `_NATIVE_TO_OR_ID` with a rate in `_RATES_USD_PER_M`. The
   scraper's synthetic endpoint creation in `refresh.py::_merge_snapshot`
   fills the gap.

2. **The OR snapshot is stale.** Re-run ingest:
   ```bash
   uv run python scripts/ingest_openrouter_catalog.py
   ```
   Then push — the hourly bot will overlay scraper prices on top.

---

## <a id="new-provider"></a>Adding a brand-new provider to TR

### Provider Operations: admission checklist

Follow the [marketplace process](https://trustedrouter.com/providers/marketplace#after-approval)
for **new providers**. Routine refreshes of existing listings are separate.

1. Meet the operator, arrange secure delivery of a dedicated revocable
   discovery/inference key, verify access and record written approval to
   integrate. Never request credentials in email or run fork code with
   production credentials. Approval is not permission to list.
2. Require one provider per fork PR using the [provider template](../.github/PULL_REQUEST_TEMPLATE/new-provider.md).
   Review the diff, gate on green checks for the final head and independently
   repeat the provider-pinned, no-fallback staging tests. Require the checker
   report, actual model identity, streaming where advertised, metering and
   price reconciliation. Coordinate any separate gateway work before launch.
3. Receive the private package via the agreed channel. Require independent
   PASS reviews from at least two distinct frontier models agreed with
   Provider Operations. Compare the actual selected model IDs, not aliases.
   Each review must cover the same PR head SHA, diff, endpoint IDs, immutable
   releases, evidence digests and results. Require a verdict per endpoint.
   Reject duplicate receipts, missing evidence, FAIL or NOT TESTED. Repeat
   both reviews on any change to the submitted code, evidence or release.
4. [Verify each signed receipt](https://trustedrouter.com/docs/receipts#verify)
   using the original request and response bytes, a distinct expected nonce,
   the signing-key attestation and trusted roots. Check issuer, freshness at
   submission, signature, key binding, model selected, body hashes and unique
   response IDs. Read the authenticated review, not an unsigned summary.
   Never include authorization headers or edit signed bytes. Keep evidence
   out of public PRs. Record the checks and decision privately.
5. Receipts authenticate the reviews, not confidential inference. Independently
   verify ZDR and the complete attestation chain for every claimed confidential
   endpoint, including all replicas and downstream operators. Verify signed
   reference measurements, weights integrity and channel binding, and repeat
   positive and fail-closed tests. At least one endpoint must qualify. No
   review grants a badge or waives CI, release, or deployment requirements.

### Implementation checklist

Touchpoints, in order:
1. `src/trusted_router/catalog.py`:
   - `PROVIDERS` dict — add a `Provider(slug=..., name=..., supports_prepaid=True)`
   - `GATEWAY_PREPAID_PROVIDER_SLUGS` — add the slug
2. Register a scheduled adapter in `scripts/pricing/refresh.py` and wire
   provider-specific inventory checks in `scripts/check_price_coverage.py`.
   Prefer first-party API rates for each exact model, region and service
   tier. Validate currency, billing units, cache and tier boundaries. Fetch
   first-party published tables only for rates the API omits. Never let
   HTML override a valid API price or mask conflicting or malformed API
   data. Record the source on mixed-source routes and test both paths.
   Read all pages through the catalog fetcher. Check every supported model
   type against real rates and the matching serving API, including input-only
   billing where applicable. Test that an unseen ID can enter discovery
   without editing a launch allowlist. Hold unsupported and unqualified
   routes, preserve price guards, and review retention separately.
3. `scripts/ingest_openrouter_catalog.py::PROVIDER_NAME_TO_SLUG` — add
   the OR-side provider name → slug mapping.
4. `scripts/deploy/secrets.sh` — add `ensure_secret_from_env_file` for
   the new API key.
5. `.github/workflows/refresh-prices.yml` — add the new
   `<PROVIDER>_API_KEY` to the per-secret pull loop, and the secret's name to
   `ci_prices_secret_ids` in `infra/ci_identities.tf` in the same pull request
   (a test fails when the two differ). The refresh reads only the secrets
   listed there. Run step 11 before merging: the post-merge Terraform apply
   fails on a grant to a secret that does not exist yet.
6. `enclave-go/internal/llm/byok.go`:
   - `directBaseURL(provider)` case for the upstream host
   - `providerNativeModelMaps` registration if native ids ≠ OR canonical
   - new `<provider>ModelMap` if needed
   - `byok_test.go` — add at least one `TestPerProviderNativeMaps` case
7. `enclave-go/internal/llm/multi.go` — wire the new client + struct field.
8. `enclave-go/internal/types/types.go` — add the `<Provider>APIKey string` field.
9. `enclave-go/internal/bootstrap/bootstrap_gcp.go` — fetch the new secret.
10. `tools/deploy-gcp-mig.sh` — `QUILL_<PROVIDER>_SECRET` default + tee-env entry.
11. Add the key to `~/.quill_cloud_keys.private`, then run `scripts/deploy/secrets.sh`.

After the admission checks, use the protected merge and release process.
Verify the live route with fallback disabled before publishing a listing.

---

## <a id="new-model"></a>Adding a model to an existing provider

Pure scraper edit:
1. Add `<native_id>: <or_canonical>` to `_NATIVE_TO_OR_ID` in
   `scripts/pricing/providers/<provider>.py`.
2. If the provider's `/v1/models` doesn't include pricing, also add to
   `_RATES_USD_PER_M`.
3. If the provider's native id differs in shape from OR canonical
   (case, slug rewrite, etc.), add the inverse to
   `enclave-go/internal/llm/byok.go::<provider>ModelMap`.
4. Push. Bot picks it up next hour; auto-deploy rolls.

---

## <a id="rotate-key"></a>Rotating a provider API key

1. Update the value in `~/.quill_cloud_keys.private` (or wherever you keep
   the canonical local copy).
2. `bash scripts/deploy/secrets.sh` — pushes to GCP Secret Manager.
3. Redeploy the GCP enclave. Secret Manager values are read at boot.

For OAuth/Stripe/non-LLM secrets, only step 1+2 needed; the Cloud Run
service re-reads on next deploy.

---

## <a id="phala-revive"></a>Spinning up Phala / RedPill again after a key issue

Phala has TWO key tiers behind the same `api.redpill.ai` host:
- **Upstream pass-through tier**: model ids like `openai/gpt-5.5`,
  `anthropic/claude-haiku-4.5`. Needs a "redpill" key — TR doesn't have
  one.
- **GPU-TEE-attested confidential AI tier**: model ids like
  `phala/gpt-oss-120b`, `phala/deepseek-v3.2`. Needs a confidential
  key from `cloud.phala.com` dashboard.

TR uses tier 2. The key lives in:
- `~/.quill_cloud_keys.private` as `PHALA_CONFIDENTIAL_API_KEY`
- GCP Secret Manager as `trustedrouter-phala-confidential-api-key`

If Phala 401s after a re-enable:
1. Run a direct probe with the keyfile value against `api.redpill.ai/v1/chat/completions`
   with a `phala/<model>` id. If 200, secret is fine; rebuild enclave.
2. If 401, get a fresh confidential-tier key from `cloud.phala.com` and
   follow [Rotate a key](#rotate-key).
3. Email our Phala contact (kept with the operator's private contacts) if Phala-side has issues.

Confidential AI docs:
https://docs.phala.com/phala-cloud/confidential-ai/confidential-model/confidential-ai-api

---

## Receipt key collection

The append-only inference-receipt key log is fed by a Cloud Scheduler job
(created 2026-08-26; recreate with the same internal-token header as the
settle-outbox drain if it is ever lost). The schedule MUST beat the fleet
page's heartbeat staleness threshold (`HEARTBEAT_STALE_SECONDS` = 11 min in
`synthetic/fleet.py`) or `job:receipt-key-collector` reads stale for most of
every cycle and the remediator pages on a healthy collector — this happened
at the original 30-minute cadence (fixed to 5 minutes 2026-08-28):

```
gcloud scheduler jobs create http trusted-router-receipt-key-collect \
  --location us-central1 \
  --schedule "*/5 * * * *" \
  --uri "https://trusted-router-vsjf6qu4la-uc.a.run.app/v1/internal/gateway/receipt-keys/collect" \
  --http-method POST \
  --headers "x-trustedrouter-internal-token=<internal gateway token>"
```

The collector verifies every key before append (kid derivation, the key
commitment in its cloud's defined place, GCP attestation chain); a kid
observed with a different key logs `ALERT receipt_key_kid_collision` and
never replaces the stored key. A Google Cloud document without the labelled
entry (`rkv1` followed by the 64-character lowercase hex commitment in top-level
`eat_nonce`) is refused. A gateway image older than the labelled-entry release
cannot register a boot (boot registration answers 400), and the collector fails
on that instance's current document: it logs `receipt_key_collection_failed`,
still stores the valid documents of other instances, answers 503 from the
collect endpoint (logging `receipt_key.collection_incomplete`), and does not
record the `job:receipt-key-collector` heartbeat, so once that heartbeat ages
past `HEARTBEAT_STALE_SECONDS` (11 minutes in `synthetic/fleet.py`) the
remediator pages via `heartbeat-stale`. An instance whose boot is not
registered still has its requests authorized, as requests from an unverified
boot: they are left out of the Stage D cohort (eligibility reason
`boot_not_accepted`), a heartbeat it sends is refused with 401
`boot_not_accepted`, the fast-path admission pilot passes them over, and a
synthetic probe run with `--expect-stage-d` against it fails. An instance's
`att_history` holds only
its own earlier documents; `receipt_key_history_skipped` is what an old-shape
entry inside an instance's own history produces when that instance's current
document is valid (skipped without counting as an error). Release the gateway
image that emits the labelled entry everywhere before deploying this check; if
a gateway ever has to be rolled back below that release, expect the 400
boot-registration failures (and with them the Stage D, fast-path and probe
effects above), 503 collect passes, and stale-heartbeat page above until it is
rolled forward again or this check is reverted.

On GCP the collector reads the gateways from
`_gateway-vms.api.trustedrouter.com`, the attested membership quill-cloud-proxy's
DNS reconciler publishes beside the canonical name in every balancer setting
([design](design/gateway-load-balancer.md), step 4, "Receipt keys"). A run
that logs `receipt_key_membership_unreadable` could not read it, or refused
it, and answers 503. The log line says which: `error=its freshness marker is
<n> s old, over the 900 s limit` means the reconciler has not verified the
record for 15 minutes; `error=its A record holds another set of addresses
than its freshness marker names` means the record changed after the
reconciler last verified it, or a resolver holds the two from either side
of a change the pass made (that clears within the records' 60 s lifetime,
so one such run is no page); `error=the record does not
exist` and `error=it has no freshness marker` mean the name, or its marker,
is not there at all; `came through an alias` means the name answered with
a CNAME, which the reconciler never writes. Check both with
`dig +short _gateway-vms.api.trustedrouter.com A | wc -l` (the instance count;
no need to paste the addresses) and
`dig +short _gateway-vms.api.trustedrouter.com TXT`
(`"v2 at=<unix seconds> set=<digest>"`; compare the time with `date +%s`,
and the digest with
`printf '%s' "$(dig +short _gateway-vms.api.trustedrouter.com A | LC_ALL=C sort -u)" | shasum -a 256 | cut -c1-16`).
A stale or missing marker means the reconciler is not reconciling the
record: look at the reconciler job's `reconcile: WARNING: membership`,
`reconcile: ERROR: membership` and `[FAIL]` lines, or for a pass below its
floor (quill-cloud-proxy `docs/runbooks/gateway-balancer.md`, "The membership
record"). A `[FAIL]` line pages through "TR Gateway: the DNS reconciler
stopped a pass on a [FAIL] guard" (`infra/dns_reconciler_alerts.tf`, #3203)
once the marker is eight minutes old, before the collector refuses the
record at 15. A resolver that cached its absence keeps failing runs until
the zone's negative-answer lifetime ends. `receipt_key_collection_failed`
with a `region target` or `targets discovered` reason is a configured target
that did not resolve, or more targets than one run reads (128). A run whose
only errors are members it could not reach is most likely a VM stopped or
deleted without a drain (a crash, a preemption, a deletion by hand) before
the reconciler's next pass; it clears within that pass, two minutes at
most, plus the record's 60 s lifetime in resolvers. A rollout's own VMs are
drained, and leave the record, before they are replaced.

Deploying the collector: #3203 merged and applied first, then
Lore-Hex/quill-cloud-proxy#1019 live (merged, the reconciler job
redeployed, and `_gateway-vms.api.trustedrouter.com` resolving with its A
record and a current `v2` marker whose digest matches that A record, by the
checks above), and only then this collector. Rolling back: revert and deploy
the collector first, then roll back the reconciler change (quill-cloud-proxy
`docs/runbooks/gateway-balancer.md`, "Rolling back"); the other order fails
every collection within 15 minutes, when the markers age out.

## <a id="azure-deploy"></a>Deploying the Azure control plane

The Azure control plane is the Container App `tr-azure-vnet` in resource group
`tr-azure` (uaenorth). `scripts/deploy/azure_control_plane.sh` deploys it. In
order, it takes the shared production deploy mutex, runs the cloud bake gate,
builds the image with `az acr build`, updates the app, applies and then
verifies the schema with `psql`, updates the `azure.trustedrouter.com` record
in Cloud DNS, and ends with the completeness check
(`scripts/deploy/verify_cloud_complete.sh`).

**From CI:** dispatch `.github/workflows/deploy-azure-control-plane.yml` on
`main`. Like the AWS deploy it takes an optional `release_sha` (a baked commit
already on `main`) and a `bake_override_reason`, and it refuses a commit whose
CI did not pass. Also like the AWS deploy, it runs the deploy script from the
release it deploys. A release from before this workflow existed carries a
script that reads the observer's secrets only from files, so under the
workflow it stops at "no observer internal token", before it changes the app.
Deploy such a release by hand.

**One-time setup for CI:** someone with Owner on the subscription runs
`scripts/deploy/azure_github_deploy_identity.sh` from a shell where `az login`
and `gh auth login` are done. It creates the managed identity
`tr-github-deploy`, trusts GitHub's OIDC token for
`repo:Lore-Hex/quill-router:ref:refs/heads/main`, grants Contributor on
`tr-azure` and Key Vault Secrets User on the one secret the deploy reads
(`tr-azure-clickhouse-read-password`, the control plane's read-only
ClickHouse user), and sets the repository variable
`AZURE_DEPLOY_CLIENT_ID`. Until it has run, the workflow's first step fails
and names the script.

**Where the observer's secrets come from:** a file in `~/.quill-secrets`, then
`~/.quill_cloud_keys.private`, then the value the running app already holds.
To rotate a value, put the new one in the file and deploy from a machine that
has it. A CI deploy has no files, so it carries the app's current values
forward.

**By hand**, from a checkout of the commit to deploy (the gate requires the
image tag to equal `HEAD`):

```
bash scripts/deploy/azure_control_plane.sh
```

## <a id="stop-remediator"></a>Stopping the remediator

The remediator (`src/trusted_router/synthetic/remediator.py`) reads the health
signals of its own cloud on a cadence and records decisions. When it has to stop
now, because it is reading too much or paging wrongly, the switch is one
environment variable on the control-plane services of that cloud:

```
TR_REMEDIATOR_MODE=off
```

`off` stops the in-process loop and ALSO every pass a scheduler requests over
HTTP: AWS's EventBridge tick (`run_remediator` on `/internal/synthetic/run`) and
GCP's scheduled worker (`/internal/synthetic/remediate`). Neither scheduler sees
a failure, so turning the remediator off does not page as a failed scheduler
run:

- AWS's tick is detached (`detach: true`), so it gets the same
  `202 {"data": {"scheduled": true}}` as always, and the pass is skipped in the
  background. A caller that waits on `/run` instead gets a 200 whose `data` has
  `"remediator_skipped": "remediator_mode_off"` and no `remediator_decisions`.
- GCP's worker gets `200 {"data": {"decisions": 0, "skipped":
  "remediator_mode_off"}}`, which it accepts as a run with no decisions.

The process logs `synthetic.remediator_skipped reason=mode_off` once, on the
first pass it refuses. On AWS and GCP, where a scheduler asks over HTTP, that
log line is how you confirm the switch took; the scheduler's own result will
not tell you.

The accepted values are `off`, `observe` and `act`; case and surrounding
whitespace do not matter. Anything else (`disabled`, `false`, an empty value)
refuses to start, so a misspelling is an error in front of you and the previous
revision keeps serving, instead of a remediator that silently kept running.

A pass that outlives `TR_SYNTHETIC_REMEDIATOR_DEADLINE_SECONDS` (15 s) answers
202 with `"deadline_exceeded": true` and `"worker": "continuing"` (the worker
thread finishes on its own and keeps the process's single-flight slot, so the
next tick gets 429 "already in progress" and skips) or `"abandoned"` (it never
started and was cancelled). One overrun logs
`synthetic.remediator_deadline_exceeded` at WARNING; the third in a row in one
process logs it at ERROR with `repeated=true`, which reaches Sentry. Each
analytics read inside a pass is capped at
`TR_SYNTHETIC_REMEDIATOR_READ_TIMEOUT_SECONDS` (5 s), so repeated overruns mean
ClickHouse is unreachable or very slow; check the analytics cluster first.

Until 2026-09-21 `off` covered only the in-process loop. Both AWS observers ran
with it set and a scheduled pass still read about 309 MB from DSQL every two
minutes. If a service runs a build older than that fix, `off` is not enough:
also remove `run_remediator` from the scheduler's request.

Where the variable lives, and whether a deploy keeps your change:

- **AWS** (`tr-cp-euw3`, `tr-cp-euw1`): the ECS task definition. It STAYS: an
  ECS release clones the live task definition and changes only the image, the
  release marker and the in-process pin below
  (`scripts/deploy/prepare_ecs_release.py`). Both services had it set to `off`
  when this was written (checked 2026-09-21).
- **GCP**: the Cloud Run service environment. It does NOT stay:
  `scripts/deploy/rollout.sh` deploys with `--set-env-vars`, which replaces the
  whole environment with the script's list, and the mode is not in that list,
  so the next deploy (several a day) returns it to the default `observe`. Set
  it live to stop the bleeding, then add it to the script in a pull request.
- **Azure**: the Container App environment. It does NOT stay either, and on
  purpose: `scripts/deploy/azure_control_plane.sh` re-asserts `observe` and
  refuses `off`, because the in-process loop is Azure's only remediation owner.
  Set it live in an emergency; keeping it off means changing that script.

Each cloud has exactly one remediator scheduler:

- **AWS**: the EventBridge tick, every 2 minutes. Every ECS release pins
  `TR_REMEDIATOR_IN_PROCESS_ENABLED=false`, adding it when the live task
  definition lacks it and refusing any other value, so the in-process loop does
  not run. The pin reaches a service with the first AWS release that contains
  it. Until a service's task definition shows
  `TR_REMEDIATOR_IN_PROCESS_ENABLED=false`, keep its mode `off`: the setting
  defaults to on (every 120 s), and on 2026-09-25 `observe` on `tr-cp-euw3`
  measured two passes per 2 minutes, the loop's and the tick's.
- **GCP**: the synthetic job's `POST /internal/synthetic/remediate`.
  `scripts/deploy/rollout.sh` and `scripts/deploy/internal_surface.sh` set
  `TR_REMEDIATOR_IN_PROCESS_ENABLED=false`.
- **Azure**: the in-process loop only; Azure has no external scheduler, and
  `scripts/deploy/azure_control_plane.sh` refuses to disable it.

Do not stop it by editing the EventBridge target by hand. That target's `input`
is owned by `infra/aws_synthetic_monitoring.tf`, and the next merge that touches
`infra/**` re-applies the whole root and undoes a live-only edit (see
`infra/README.md`). Changing what the tick asks for is a pull request against
that file.

Before turning the AWS remediator back on, deploy a build that includes the
batched route-health reads (#1000) and then watch DSQL `BytesRead` per minute
for the Paris cluster (`AWS/AuroraDSQL`, `ClusterId`
`tnt642i3ofzpn5z62msacutpuu`). Baseline is about 1.6 MB/min. On the pre-#1000
build (`a31daa4`) one pass read a flat ~309 MB, about 287 ReadDPU per minute
against a baseline of 6.

## <a id="settle-outbox"></a>Settle outbox: flip, verify, monitor, roll back

### Dedicated warm worker (GCP release companion)

Every GCP production release runs `settle-drain-worker` in
`.github/workflows/deploy-production.yml` after `rollout-secondaries` succeeds.
It invokes `scripts/deploy/settle_drain_worker.sh` under the parent's
`TR_DEPLOY_MUTEX_OPERATION`; finalization waits for the worker as well as the
other release jobs. A `TR_DEPLOY_HOLD_REGIONS` hold covering `us-central1` or
`all` logs `held: settle-drain worker not deployed` and exits successfully before
any cloud call. With a healthy parent, finalization can then release the reservation.

The script requires the inherited GCP lease, checks the bake gate, and uses the
**serving router revision's image and service account**. Normally it requires
successful CI for that exact source commit. Only the same release's reviewed
`hotfix=true` workflow input skips that CI check, with the parent's hotfix warning;
lease, bake, image/source validation and post-deploy verification still run.
A real worker deployment or verification failure retains the parent's GCP
reservation. Follow the [coordinator recovery procedure](design/two-cloud-rollouts.md#recovery)
for that case; no independent lease is acquired or released.

The service `trusted-router-settle-drain` runs `TR_SERVICE_SURFACE=settle-drain`
in **us-central1**, with min=max=1, always-allocated 1 CPU and 2 GiB memory.
The only HTTP route is `GET /health`, used by startup/liveness probes, with
internal ingress and no unauthenticated invoker. Direct VPC egress uses the
router's `TR_CLOUD_RUN_NETWORK` / `TR_CLOUD_RUN_SUBNET` (default `default`)
and `private-ranges-only`, so fastpath-envelope retries can reach private
front doors. Image, runtime identity, exact env/secret bindings, absence of
volumes and invoker IAM are checked after each deploy.

First deployment enables fast drain on this service. Router fast drain,
async admission and protection stay **false**; fresh fleet health alone cannot
open admission. The worker drains NULL-version retry rows and publishes fleet-v1.
Keep the five-minute legacy scheduler and existing shadow-v2 router pins.

An enabled worker can be replaced directly. During revision overlap, row claims
remain conditional on lease expiry; reservation first-writer claims prevent a
second money apply, health writes reject an older observation, and the shared
publish cadence admits one winner per interval. Service min=max=1 remains the
steady-state limit; a brief old/new overlap does not require stopping the worker.

Worker-only pins (prefix `TR_SETTLE_OUTBOX_`):

| Setting | Value |
| --- | ---: |
| `FAST_DRAIN_ENABLED` | `true` |
| `POLL_INTERVAL_SECONDS` | `1` |
| `PASS_BUDGET_SECONDS` | `2` |
| `LEASE_SECONDS` | `30` |
| `WORKER_CONCURRENCY` | `4` |
| `CLAIM_BATCH` | `4` |
| `WORKSPACE_SLOTS` | `2` |
| `HEALTH_PUBLISH_INTERVAL_SECONDS` | `1` |
| `STALL_SECONDS` | `26` |

Use the router's Spanner database/service account, protection=true, settle
outbox enabled, typed/generation records and both durable analytics outboxes,
with operational sink=outbox. The sole application secret is `TR_SENTRY_DSN`,
using the router's Secret Manager binding. No gateway/provider/payment/signing
or ClickHouse credentials are mounted. No analytics drains, auto-refill,
shadows, startup harness, routing/edge publishers or synthetic starters run.
**No purge or reaping runs on the worker.** The legacy scheduler retains its
existing purge and limit-200 reaper, once per pass.

The worker holds at most two rows of one workspace at a time. Their claims and
done-marks overlap and their applies take turns, serving one workspace at about
eight settles a second instead of six. `wait_seconds` on `async_drain.timing`
is the time a row waited for its workspace's turn. Setting the pin to 1
restores one row at a time.

Completed scan/apply units service due publication of
`settle_drain_control / fleet-v1`. The existing bounded snapshot includes all
unresolved versions, leased and dead rows; its ages/completeness remain honest.
A busy pass can publish at completed slots. There is no timer heartbeat and no
publication from failed claims. If useful drain progress stops, evidence ages
out and new admission closes at five seconds. Local timers suppress not-due
cadence transactions.

A pass starts no new apply after its 2 s budget. A row whose claim finishes
past the budget is handed back at once rather than held for the 30 s lease
(`async_drain.deferred ... reason=deadline released=1`), since an unapplied row
ages in the published p95 and one such row closed admission fleet-wide on
2026-11-05. `released=0` means the row was no longer this worker's claim, or no
longer pending. `released=error` means the release raised: its 1 s budget ran
out or the write failed. Whether it took effect is then unknown; if it did not,
the lease runs out as before (also logged as `async_drain.release_failed`).
`released=none` marks a deferral that tries no release: a claim deferred
because the worker is stopping (`reason=stop`) keeps its lease until it lapses,
and an expired lease (`reason=lease`) has nothing to free. While fewer than 20
rows are unresolved (pending or dead), the published p95 is the oldest one's
age. A row's age counts from its creation, except a settle intent in its inline
grace: a pending row that is not async and that the drain has neither attempted
nor parked. The two-commit settle and the fast-path pilot write those due 60 s
later, so that their own inline settle can finish first, and the p95 counts
each from when it falls due (`next_attempt_at`, at most 60 s after it was
written). So one async, retried, parked or dead row more than 5 s old, or one
intent more than 5 s past due, closes admission until it is resolved.
`oldest_unresolved_age_seconds` still counts every row from its creation. If
the read behind that recount fails, the publisher publishes creation ages
instead. The publisher runs only in the drain worker, whose output keeps no
text from the publisher's module, so the failure line (`async admission read
failed operation=drain_grace` in the code) ships as
`logger=trusted_router.storage_gcp_async_admission level=WARNING
exception_class=none`, at most once a minute per cause.

One kind of parked row is the exception: a leased intent the fast path has
not decided, parked with `last_error = 'fast path undecided'`
(`async_drain.timing outcome=park_leased_undecided`). Its age is the fast
path's time, hours after an owner crash, so the p50 and p95 leave it out until
its park falls due (at most five minutes) and count it from then. A record
with `p95_age_seconds` near zero, `oldest_unresolved_age_seconds` in the
thousands and admission open is therefore expected while such a row waits; it
is not a broken publisher. The row still counts in `backlog_count`,
`sample_count` and `frozen_micro`. The drain parks a row with this note only
until it is three hours old, so the exception ends when the last such park
falls due, between 3 h and about 3 h 5 min. After that the drain still asks the
fast path every five minutes and spends no attempt, but the note is `fast path
undecided for over three hours` and the row counts from its creation. The
exception is not applied at all when more than 100 unresolved rows are between
5 s and about 3 h 5 min old: every age then counts, so a fast path deciding
nothing for many requests closes admission.

With the note `fast path undecided for over three hours`, the last try had no
answer of the lease that it could book. Read the authorization and both its
rows in `tr_settle_outbox`, by their keys. If the row is a refund and there is a
settle's row too, look at that one: the lease may have decided for the settle,
which a refund cannot book. The other row's status and `last_error` say what it
waits for, and `dead` needs a person. Otherwise look at the lease. Most often no
front door answers the drain, or the lease has not closed, because its auditor
stopped there or none runs
([fastpath-alerts.md](runbooks/fastpath-alerts.md)). Do not resolve the row by
hand: the next try that gets an answer it can book finishes it. The overdue
alert below reports such a row. A row with no creation time, which that alert
cannot report, is not kept waiting: it spends its attempts, toward `dead` and
its alert.
If the read behind this fails, the publisher publishes the ages without it.

The worker's logs do not say why such a row waits. Its `settle outbox leased
intent undecided ... why=...` warning ships from the worker as
`logger=trusted_router.services.settle_outbox_apply level=WARNING
exception_class=none`, with neither the row nor the reason, and a failed read
(`operation=drain_leased_wait` in the code) ships as the same
`logger=trusted_router.storage_gcp_async_admission` line as a failed grace
read: the two cannot be told apart there.

A reason reaches a log only when a router process asked the fast path, since
a router's logs keep their text. There are two such cases. A router that
settled a leased authorization inline, asked the fast path and got no
decision wrote `fastpath pilot terminal undecided, left to the drain
authorization_id=... why=...`: that line gives the authorization id and the
reason (the row's key is that id with its intent kind). And the `leased
intent undecided` warning keeps its text, `why=` included, when a router
process applied the row (the scheduled drain route, or a settle the gateway
sent in `sync` mode). A settle accepted in `async-v1` mode is neither: the
router only stores the row, the worker is the first to ask the fast path, and
no log carries the row's id or its reason. For such a row, and whenever the
router lines are absent, read the fast-path owner's logs around the time of
the park. With an id, read the row itself (`last_error`, `next_attempt_at`).

#### <a id="unresolved-settle-outbox-age-overdue"></a>Unresolved settle outbox age overdue

After a health publication wins its claim and its control-row commit returns
success, the publisher classifies the committed snapshot solely from the
evidence admission already holds in memory (the alert makes no database read of
its own, so it never delays publication or changes admission's queries or
published record). When a confirmed pending age exceeds 60 s (the
healthy-worker completion objective in `docs/design/async-settle-outbox-v1.md`),
it writes one WARNING counter line carrying aggregate counts only (no
workspace, key, authorization or amount):

`WARNING trusted_router.storage_gcp_async_admission metric=settle_outbox_unresolved_overdue_total `

On an API service the tail records `oldest_seconds=N backlog=N`, where
`oldest_seconds` is the integer floor of the largest confirmed unresolved
pending age after admission's bounded inline-grace and leased-wait adjustments.
Because the alert makes no database read of its own, it only has admission's
5-to-66 s inline-grace lookup (`GRACE_ROW_LIMIT = 100`) and (only when
`p95_age_seconds > 5`) its 5-to-11,101 s leased-wait lookup
(`LEASED_WAIT_ROW_LIMIT = 100`). A pending row older than 66 s that admission's
grace read did not cover and that is not a verified leased wait is marked
inconclusive from 66 s through 121 s (it could be an untouched inline intent
within its 60 s grace plus the 60 s alert threshold plus 1 s margin), and is
confirmed overdue once its creation age is over 121 s (when even an untouched
inline intent due 60 s after creation is over 61 s late) only when admission
also ran a complete leased-wait lookup (requiring `p95_age_seconds > 5`, no
truncation, and at most `LEASED_WAIT_ROW_LIMIT` rows in range) or the row has
passed 11,101 s. Therefore the alert notices an untouched inline intent once it
is over 121 s old (reporting its creation age, for example `oldest_seconds=121`
at 121.1 s and `oldest_seconds=122` at 122 s) only when that leased-wait lookup
rules out a leased wait; if the leased-wait lookup is skipped (for example, when
a larger fresh backlog such as 19 one-second-old rows beside one old row keeps
`p95_age_seconds <= 5`, as detailed below), capped, or fails, the row emits the
inconclusive counter until either a complete leased-wait lookup runs or its
creation age passes 11,101 s. Likewise, the threshold is
strictly greater than 60 s, so a confirmed 60.1 s row (for instance, a parked
row at 60.1 s covered by admission's 5-to-66 s grace lookup, or a leased-wait
park 60.1 s past due) triggers and prints `oldest_seconds=60`. Behind the settle
drain worker's output boundary (`services/settle_drain_observability.py`) the
line keeps the counter name in the same position and scrubs the rest to
`logger=trusted_router.storage_gcp_async_admission level=WARNING exception_class=none`.

**Alert `TR Settle: unresolved outbox age overdue`**
(`infra/settle_outbox_age_alerts.tf`) uses a log-based alert condition
(`condition_matched_log`) sharing the same overdue filter as the
`settle_outbox_unresolved_overdue` log-based metric (the policy does not watch
the metric itself). It notifies at most once an hour while lines keep coming,
closing automatically 30 minutes after the last line. The monitoring backend
tracks crossing, repeat cadence and recovery across processes and restarts, so
the publisher keeps no process-local alert state.

Delivery semantics: the counter line is written only after the control-row
commit returns success, giving at most one best-effort line per acknowledged
winning unhealthy publication (aborted attempts, retries that lose to a newer
observation, and failures before commit emit no line). A delayed line after a
newer healthy commit is possible if an earlier winning unhealthy commit returns
after the newer healthy commit lands; the line reflects a genuinely committed
observation, though not necessarily the latest durable state at emission time.
A line can be lost on a crash between commit and logging, on a swallowed
logging handler failure, or on an unknown commit outcome (the commit lands on
the server while the client raises `Unknown`). Sustained incidents recover on
later publications.

What the email means: pending settle or refund work has stayed unresolved past
60 s after inline-grace and leased-wait exclusions. This catches rows parked
without an attempt limit under `PARK_TYPED_UNAVAILABLE` (so uncertain
read/write failures or temporary capability outages do not push recoverable
rows to `dead`), overdue retries, expired leased-wait parks, and intents that
the fast path has left undecided for over three hours. Note that a
row leaves the leased-wait exclusion immediately when its `last_error` changes:
one `PARK_TYPED_UNAVAILABLE` failure (or other non-leased-wait park) after an
hour-long legitimate leased wait can report roughly `oldest_seconds=3600` at
once, which reflects the row's total age since creation rather than an
hour-long storage outage. Dead rows do
not trigger this alert: they remain in the published health record and
admission accounting, while existing `lost-charge` and `exhausted-retries`
alerts cover actionable dead transitions and deterministic invalid rows are
unpaged (`docs/design/durable-settle-outbox.md`).

When a winning publication has no confirmed pending row past 60 s but its
evidence is inconclusive (a skipped, failed, or capped inline-grace or
leased-wait lookup that leaves an old pending row unverified, a non-leased-wait
pending row between 66 s and 121 s not covered by admission's grace read, a
truncated backlog, an invalid status, or a missing, epoch, or future pending
creation timestamp), it writes
`metric=settle_outbox_unresolved_inconclusive_total`, counted by the log-based
metric `settle_outbox_unresolved_inconclusive` and not notified (admission stays
conservative). Admission keeps its exact 5-to-66 s inline-grace lookup
(`GRACE_ROW_LIMIT = 100`) and reads 5-to-11,101 s leased waits
(`LEASED_WAIT_ROW_LIMIT = 100`) only when `p95_age_seconds > 5`. The alert
issues no database reads of its own; after commit it classifies from those
in-memory results using integer-microsecond arithmetic matching the serialized
SQL `@since` and `@until` bounds (`>= @since` and `< @until`). Because inline
grace (`last_error IS NULL`) and leased waits (`last_error='fast path
undecided'`) are mutually exclusive, a failed, capped, or skipped read makes
only the rows it would have decided inconclusive and never discards rows the
other successful read already verified (reconciled by creation timestamp and
multiplicity). Future creation timestamps are checked only when a pending row's
creation timestamp is strictly later than `observed_at` (in integer
microseconds); the intended clock ordering is `observed_at <=
snapshot_read_timestamp <= worker_heartbeat`, and rows at or before
`observed_at` are treated as non-negative ages without consulting the snapshot
cutoff. When the snapshot's own read timestamp is available and at most 1.5 s
(`HEALTH_BACKLOG_READ_SECONDS`) ahead of the fallback `max(observed_at,
worker_heartbeat)`, the alert uses that snapshot timestamp plus a 50 ms
clock-skew tolerance (`ALERT_SNAPSHOT_SKEW_TOLERANCE_SECONDS`, inclusive) as the
arrival cutoff instead of response receipt time, treating rows at or before that
cutoff as age zero and rows beyond it as inconclusive; a snapshot timestamp more
than 1.5 s ahead of `max(observed_at, worker_heartbeat)` is discarded in favor
of the fallback (and if reading the snapshot timestamp fails or returns
unavailable, the publisher keeps the committed record unchanged and likewise
uses the fallback). If post-commit alert classification raises an unexpected
exception, the committed record and publication return value stay unchanged and
the publisher emits `metric=settle_outbox_unresolved_inconclusive_total`. A
sustained `settle_outbox_unresolved_inconclusive` count without an overdue
notification can coexist with severe real lag: for example, 101
typed-unavailable rows aged 500 s exceed the 100-row leased-wait cap, so
admission closes while the publisher skips the lookup and emits only the
inconclusive counter (no overdue notification) for that range; a truncated
backlog with no valid pending row past 11,101 s, persistent exclusion-lookup
failures (`drain_grace` or `drain_leased_wait`), capped grace reads, skipped
leased-wait reads while `p95_age_seconds <= 5`, or malformed pending timestamps
likewise suppress confirmation and need investigation using the worker logs and
the bounded lookup below.

Async admission requires a fresh, valid, `complete=True` health record with
`p95_age_seconds <= 5` (`services/async_settle.py`): an incomplete record
(truncated backlog, invalid field, or missing, epoch, or future creation
timestamp) closes admission even when `p95_age_seconds` is low. When the
record is complete and fresh, a larger fresh backlog (20 or more unresolved
rows for a single old row) can keep `p95_age_seconds <= 5` and leave admission
open; because admission skips its leased-wait lookup while `p95_age_seconds <= 5`
and the alert makes no read of its own, an old pending row between 60 s and
11,101 s that was not returned by admission's grace read emits the inconclusive
counter until either `p95_age_seconds > 5` triggers admission's leased-wait
lookup or the row passes 11,101 s (past which it cannot be a leased wait and
triggers the overdue alert even while admission stays open). The alert also
evaluates the exclusion-adjusted maximum unresolved pending age, which differs
from the persisted raw `oldest_unresolved_age_seconds` in the health record
(which keeps creation age for every row, including dead rows, inline-grace rows,
and leased waits).

What to do: locate the stuck pending rows safely without scanning
`tr_settle_outbox` or filtering `last_error` on the base table. Use
`PRIORITY_LOW`, short deadlines, bounded pages (`LIMIT`), and no retries: first
seek a bounded creation-time range through
`FORCE_INDEX=tr_settle_outbox_unresolved` selecting `unresolved_at`,
`authorization_id`, `intent_kind`, and `status` with deterministic tie-breaker
ordering (`WHERE unresolved_at IS NOT NULL AND unresolved_at >= @since AND
unresolved_at < @until ORDER BY unresolved_at, authorization_id, intent_kind
LIMIT @limit`). To page stably across rows that share a timestamp (especially
the epoch sentinel `TIMESTAMP '1970-01-01T00:00:00Z'` for missing `created_at`
values), continue each page with keyset predicates on the last returned row:
`AND (unresolved_at > @last_unresolved_at OR (unresolved_at =
@last_unresolved_at AND (authorization_id > @last_aid OR (authorization_id =
@last_aid AND intent_kind > @last_kind))))`. Then read `last_error` for each
returned pending candidate by both primary-key columns (`WHERE
authorization_id=@aid AND intent_kind=@kind`) and inspect `last_error` locally. Check storage
transport health for persistent uncertain RPC failures (`Unknown`,
`Cancelled`, or availability errors) and verify that required typed recording
capabilities (generation records, activity outbox, and benchmark outbox) are
enabled on the worker. Fix the underlying store or capability outage and let
the drain recover the pending rows automatically rather than deleting or
force-dead-lettering them.

The worker drains both NULL and async versions: an open
reservation blocked by an accepted async sibling parks under protection; once
terminal, the NULL row has the same outcome/alert/state as an ordinary loser.

Liveness uses completed units and the existing **local** Spanner RPC counters.
RPC starts only refresh process liveness; they never publish fleet health.
An apply can span multiple transactions, so these counters distinguish useful
I/O from a wedged unit. The existing per-RPC cap is 20 s; retry backoff is at
most 4 s, cleanup at most 2 s, and a leased front-door call between Spanner RPCs
is bounded to 5 s (normally 1.5 s). The 26 s minimum allows the longest 20+5 s
gap plus one second scheduling margin. No money RPC bound or priority changes.
A monitor checks every 0.1 s; at `STALL_SECONDS` without local progress it dumps
all thread stacks (no locals) and calls `os._exit(70)`. `/health` uses the same
threshold. Caught fast failures stay live, never refresh fleet evidence, and do
not cause restart storms. Persistent blocking can still cause repeated exits.
The dump uses the shared `stall_dump_fd` helper: on Cloud Run's Linux /proc,
its separate nonblocking stderr descriptor cannot wait on a full logging pipe.
It never cancels or re-arms the listener's faulthandler timer. The worker deployment
also pins `TR_LOOP_STALL_EXIT_SECONDS=30` because CPU stays allocated:
that C watchdog covers an event-loop/GIL wedge even when the drain's Python
monitor cannot run. Only the listener owns the process-wide delayed timer.

Crash/wedge arithmetic, measured from a claim immediately followed by failure:
`max(30, 26.1 + E + R) + 1 + 0.8 + A` seconds, where E is stack-dump/exit
time, R is measured replacement startup and A is claim/apply/resolve time.
Lease expiry runs concurrently with detection/startup, not afterward. With
illustrative E≤1, R=10 and A=5 this is **43.9 s**; these are acceptance-budget
placeholders, not measurements. With those A/E values, startup must be under
about 26 s to fit 60. Ordinary process death omits the 26.1 s detection term.
If a GIL wedge prevents the Python monitor running, use the listener's 30 s
threshold in place of 26.1 s: the same illustrative budgets total **47.8 s**.
Late stalls add time already spent since acceptance. Outages, large backlogs,
park retries and OS scheduling cannot prove a universal 60 s bound. E≤1 s is
an operational budget to verify, not a hard real-time guarantee: nonblocking
writes remove the unbounded stderr-backpressure wait, but do not bound CPU
scheduling. On platforms without /proc the shared helper retains #2145's logged
blocking fallback, so that budget does not apply. Measure exit and cold start
and verify the nonblocking descriptor in the Linux image before rollout;
if the measured sum fails, the smallest timing change is shortening replacement
startup (or a separately reviewed tighter RPC budget to lower STALL), not
lengthening leases or weakening fencing.

Legacy bulk candidate SQL adds `AND async_version IS NULL` **before** its
`LIMIT @limit` (`2 * caller_limit`, at most 1000), retaining
`FORCE_INDEX=tr_settle_outbox_due_v2`, sparse predicates and ordering. An async
prefix can no longer hide NULL-version candidates. Bulk leases remain 300 s.
After the NULL-row loop, a bounded recovery phase uses the pass's remaining
240 s budget. It scans the 16 shards with the same low-priority, no-retry,
200 ms, limit-2 query mechanics, restricted to async versions. It reads
`settle_drain_control / fleet-v1` by complete primary key only when needed.
Ownership is fresh only if strict parsing succeeds and **both** observation
and heartbeat ages satisfy `0 <= age < 5`; p95 and completeness are not part of
ownership. Missing/invalid/unreadable/future/stale health permits recovery.
Each recovery claim takes at most one row, with `min(configured lease, 30 s)`,
and immediately applies it before another claim. It never publishes health.
Protection off leaves async rows untouched and logs only a bounded due count.

For a worker that stays absent, last-resort recovery is one watchdog interval
(300 s) plus at most one short lease (30 s) plus apply time, provided the row
fits the pass's remaining budget/capacity. The 60 s objective applies to the
healthy worker and crash reclaim, not the five-minute backup. An arbitrarily
large backlog or a pass whose NULL work consumes its budget can require more
watchdog passes; alert on accepted-row age rather than claiming a hard bound.

Idle worker upper rates, excluding session/retry overhead: **16 read-only
shard queries/s + 1 unresolved snapshot scan/s + 1 health-cadence transaction/s
+ 1 fleet-publish transaction/s**. No housekeeping cadence transaction. The
watchdog adds at most **16** bounded read-only recovery queries per idle pass
(16/300 = **0.0533/s**), no health read or new writes when empty. Existing
NULL candidate/reaper operations remain. SQL limits bound returned rows;
version filtering on the existing due index does not promise a physical scan
bound under an arbitrarily large version-skewed backlog. Keep the 45% CPU alarm.

Worker handlers replace non-worker records with logger, severity and exception
class only, removing message, args, exception/stack text and every extra field.
Worker events contain fixed codes, aggregate counts and exception classes.
Other surfaces retain their logging. Direct `ops_alert` pages reach the same
Sentry destination with the existing allowlisted alarm fingerprints, but no raw
message, customer tags, breadcrumbs or exception data. Idle logs are a minute
summary; fleet snapshots are DEBUG. Confirm a test money alert reaches paging
before enabling admission.

The config-as-code off switch is the single
`"TR_SETTLE_OUTBOX_FAST_DRAIN_ENABLED": "true"` pin in
`scripts/deploy/settle_drain_config.py`. Change it to `"false"` and release to
keep the service deployed, idle and healthy. No other pin needs to change.
A normal stop should disable async admission first if it has subsequently been
enabled and resolve accepted rows. Off logs once and initializes no Spanner
store. SIGTERM stops new claims and joins for at most eight seconds; in-flight
work retains its fences and abandoned claims expire normally. Never clear leases
manually; retain the legacy watchdog.

For an emergency stop, update **only** the worker service, then land the idle
literal so the next release preserves the stop:

```bash
gcloud run services update trusted-router-settle-drain \
  --project=quill-cloud-proxy --region=us-central1 \
  --update-env-vars=TR_SETTLE_OUTBOX_FAST_DRAIN_ENABLED=false
```

This temporary update takes effect as the idle revision replaces the active one;
it does not revoke in-flight work. The next release reapplies the literal, so an
enabled literal will turn the worker back on. Confirm the serving worker has
fast drain false and `/health` is idle, and that fleet-v1 stops refreshing.

Post-deploy acceptance (before opening any async pilot):

- Verify the deployed image/service account match the serving router, min=max=1
  with one steady-state instance, always-allocated CPU, private ingress/invocation,
  expected network/subnet/egress, probes and sole Sentry binding. Allow only brief
  revision overlap and confirm the old revision drains away.
- Sample fleet-v1 `observed_at` age every few seconds using complete-primary-key
  reads; verify cadence while enabled and no publication while idle. Routers
  must still have async admission/protection/fast drain false.
- Verify the idle Spanner operation rate above and that existing Spanner alerts
  stay OK; do not change the 45% CPU alarm. Check booking/outbox latency on any rows.
- Retry one real due NULL-version fastpath-envelope row through the worker:
  confirm it reaches its private front door, receives a terminal decision and
  resolves durably instead of repeatedly parking as leased-undecided. Verify
  network/firewall/IAM reachability with authorized evidence; do not add customer
  identifiers to worker logs.
- Confirm a test money alert reaches Sentry paging. Rehearse crash, wedge and
  worker-absent recovery; verify Linux's nonblocking dump/exit and **measure
  replacement-start timing**, dump/exit E and apply A against the arithmetic above.
  Require measured p95 <=5 s and <=60 s within the declared healthy-worker/restart
  envelope before opening admission; the documented timing examples are budgets,
  not production measurements.


Durably recover completed charges whose settle intent was recorded but whose
inline settle result was lost. See `docs/design/durable-settle-outbox.md`.
The correctness spine is the reaper guard; drain cadence affects latency only.

The flip is config-as-code. Add `TR_SETTLE_OUTBOX_ENABLED=true` to the
`ENV_VARS` array in `scripts/deploy/rollout.sh`, then merge to `main`.

That merge is the production flip:
1. CI gates the change.
2. `rollout.sh` creates Cloud Run revisions with `--no-traffic`.
3. `staged_traffic.sh` ramps traffic by named revision.
4. Watchdog canaries auto-roll traffic back on failure.
5. Cold regions keep their previous revision on a normal merge. After the
   hot-region rollout completes, run the deploy workflow via
   `workflow_dispatch` with `deploy_cold_regions=true` to bring them to the
   same revision: `gh workflow run deploy.yml -f deploy_cold_regions=true`.
   The interim mixed state is safe: a flag-off region simply keeps the old
   byte-identical settle path, its charges just aren't outbox-protected yet.

**WARNING**: never flip this with a bare
`gcloud run services update --update-env-vars`. Cloud Run traffic is pinned to
named revisions here; template-only env changes can serve ZERO requests. This
was learned on 2026-07-04. Always verify the env on the SERVING revision:

```bash
gcloud run services describe trusted-router --region=us-central1 \
  --project=quill-cloud-proxy --format="value(spec.traffic)"
gcloud run revisions describe <pinned-revision> --region=us-central1 \
  --project=quill-cloud-proxy --format="value(spec.containers[0].env)" \
  | tr ';' '\n' | grep OUTBOX
```

After the deploy workflow completes, verify rows flow and complete inline:

```bash
gcloud spanner databases execute-sql trusted-router \
  --instance=trusted-router-nam6 --project=quill-cloud-proxy \
  --sql="SELECT status, intent_kind, COUNT(*) n FROM tr_settle_outbox GROUP BY 1,2"
```

Expect `done` to grow with settle traffic. Expect `pending` near zero at steady
state; pending rows are in-flight or crash-orphaned and freeze their holds by
design. Replayed settles (`already_settled`) never enqueue, so an empty table
under replay-only traffic is normal.

Verify there are no alert lines. Search Axiom's `trusted-router-logs` dataset
for `"ALERT settle outbox"` (app logs at or above `TR_AXIOM_LOG_LEVEL` ship
there; see Monitoring signals below for what Cloud Logging carries).
Equivalent state-based check that needs no log access at all — dead rows are
the alert-worthy terminal state:

```bash
gcloud spanner databases execute-sql trusted-router \
  --instance=trusted-router-nam6 --project=quill-cloud-proxy \
  --sql="SELECT COUNT(*) FROM tr_settle_outbox WHERE status='dead'"
```

Spot-check settle latency is unchanged in `httpRequest.latency` for
`/internal/gateway/settle`.

Do not locate a canary authorization by scanning `tr_gateway_authorization.payload`.
The payload JSON is intentionally not indexed; a production scan can consume millions
of row reads and compete with customer billing traffic. Use the bounded verifier, which
resolves the existing idempotency index and then uses primary-key reads:

```bash
uv run python scripts/verify_gateway_authorization.py \
  --workspace-id <workspace-id> \
  --key-hash <key-hash> \
  --idempotency-key <canary-idempotency-key>
```

When the authorization ID is already available, prefer
`--authorization-id <gwa-id>`; that path is primary-key-only. The verifier emits only
billing and routing metadata. It never emits prompt or response content.

Resume the drain after the flip. The job already exists and is paused:

```bash
gcloud scheduler jobs resume trusted-router-settle-outbox-drain \
  --location=us-central1 --project=quill-cloud-proxy
```

Every 5 min it POSTs
`/v1/internal/gateway/settle-outbox/drain?limit=100` with the internal-token
header and returns `{claimed, outcomes, recovered_micro, purged, reaped, deferred}`
(`deferred` counts claimed rows left leased and untouched because the pass hit
its 240s wall-clock budget; the next tick reclaims them after the lease lapses). It also
purges `done` rows older than 30 days; it never purges `pending`, `dead`, or
`release_approved`. The drain also reclaims expired abandoned unleased reservation holds
(limit 200/tick); frozen `pending`/`dead`-guarded holds are never reaped, and
`gateway.reaped` counts only unleased holds. After the drain response is sent, a
background pass (one at a time per process) scans up to 200 expired unguarded leased
rows earliest expiry first and reads each from its lease (leaving unstarted rows first
for the next tick, and pushing out by the grace any row whose reconcile raises). The
whole pass, its scan included, has 240 s. It logs `fastpath leased reap reconciled`,
with `not_reached` when it did not start some of the rows it scanned (rows past the
200 are not counted there; they are next in line) and `released_hold_micro` for
uncharged ends. That amount is what the rows
themselves reserved. A leased hold's money is held by its lease and its row reserves
nothing, so leased releases add to the counts and 0 to the amount.

Outcome cheat-sheet:

| Outcome | Action |
| --- | --- |
| `settled_now` | Recovered charge; info log only. |
| `already_settled_with_charge` | Benign done; review low-priority flags from log warnings. A leased settle also ends so, with nothing recovered, when its lease had already been refunded or released, or had settled an earlier delivery at another price: the records follow the lease. |
| `reaped_snapshot` | Benign done: the hold's lease (or the reaper) had already charged the last heartbeat's snapshot. The warning logs the late actual cost, which is not charged. |
| `already_settled_legacy` | Benign done; review low-priority flags from log warnings. |
| `already_released_free` on a settle row | DEAD plus `ALERT settle outbox lost charge`; invariant violation. Investigate. A human may set `status='release_approved'` to let the reaper free the hold only after confirming the charge is genuinely unrecoverable. |
| `reservation_missing` | Dead plus alert; investigate missing reservation state. |
| `invalid_row` | Dead; no page. |
| `park_typed_unavailable` | Typed-store outage; retries without burning attempts. |
| `resolved_zero_cost_elsewhere` | Benign $0 race (reaper free-release or a refund won); done, no page. The activity index is attempted first whenever the row carries a generation, so this outcome means the index SUCCEEDED; if it fails the row stays `activity_pending` and keeps its payload. |
| `activity_pending` | Rolling-legacy only: charge committed but its historical Bigtable activity-index write failed. New typed rows atomically enqueue ClickHouse delivery and cannot enter this state because of a mirror failure. |

`activity_pending` is the one outcome where the terminal transition is NOT a
money problem. The charge already committed in Spanner (the billing source of
truth) *before* the index attempt. It is reached both from a fresh `SETTLED`
finalize and from the `ALREADY_SETTLED` replay branches, so seeing it on a
replay is normal. The customer is billed correctly; only the per-request
Bigtable activity row is missing, so the request may be absent from their
activity view.

This section is retained only to drain rows created by revisions predating the
Spanner operational outbox. Once the retirement gate has confirmed there are no
such rows, a Bigtable outage cannot create new `activity_pending` work.

Two things about this outcome are easy to get wrong:

**The window measures continuous unrepaired-activity time, not row age.** It
starts at the first `ACTIVITY_PENDING` observation and is carried forward in the
park note (`last_error` = `bigtable activity index pending since=<ts>`). A row
that sat behind a typed-store outage for a day and then fails its Bigtable write
once has a *fresh* window — the clock is about the activity failure, not the
row. A `park_typed_unavailable` **preserves** an existing stamp rather than
clobbering it, so typed-outage time counts toward the window and the six hours
is a genuine bound; without that, alternating activity and typed failures would
reset it forever, since `park()` never burns attempts. A generic apply error
does rewrite `last_error` and restart the window, but that path burns an
attempt, so `max_attempts=8` bounds it. Read an expired row precisely: activity
stayed unrepaired for six hours and the most recent index attempt failed. It
does NOT prove Bigtable was failing throughout — typed-outage time ages the
stamp too, so some of that window may be time Bigtable was never attempted.
Check Bigtable health directly rather than inferring it from the alert.

**The row goes `dead`, not `done` — and that is the point.** `mark(done=True)`
NULLs `settle_body`, and for a gateway/typed request that payload is normally
the only repair evidence there is: typed finalize skips the generic
`generation` / `generation_by_workspace` entity writes (the legacy
request-record compatibility fallback still writes them, so a rolling-legacy
workspace may have them), and
`POST /internal/reconcile/generation-activity` repairs by scanning
`generation_by_workspace`. **That endpoint therefore repairs nothing for these
rows** — it is for legacy `add()` callers. Do not reach for it here. `dead`
preserves `settle_body`, stops the drain re-doing the full apply every 60s, and
puts the row in the `status='dead'` queue that is already monitored above.
Retention stays pinned (`terminal_at` NULL) on the reservation and gateway
authorization, which is correct: those records are the evidence a human needs.
Pinning is now bounded by operator response instead of unbounded.

Repairing `ALERT settle outbox activity repair expired` (the alert carries
`authorization_id`, `generation_id`, `request_id`, `reservation_id`):

1. Fix the underlying Bigtable problem first — check the
   `bigtable.activity_index_write_failed` logs for this `generation_id` and the
   [Spanner or Bigtable is degraded](#storage-degraded) section. Re-driving the
   row before Bigtable is healthy just fails again.
2. Re-arm the row. `settle_body` is intact on a `dead` row, so the drain can
   simply retry it — `due()` selects `status='pending' AND next_attempt_at <= now`:

   ```bash
   gcloud spanner databases execute-sql trusted-router \
     --instance=trusted-router-nam6 --project=quill-cloud-proxy \
     --sql="UPDATE tr_settle_outbox SET status='pending', next_attempt_at=CURRENT_TIMESTAMP(),
            lease_owner=NULL, leased_until=NULL, last_error=NULL
            WHERE authorization_id='<authorization_id>' AND intent_kind='settle'
            AND status='dead' AND last_error='activity_repair_expired'"
   ```

   The `last_error='activity_repair_expired'` predicate is load-bearing: it scopes
   the re-arm to THIS cause, so a mistyped or stale authorization id cannot
   silently resurrect an `already_released_free`, `reservation_missing`, or
   `invalid_row` dead row — those are money questions that must stay frozen for a
   human. If the statement reports 0 rows updated, you have the wrong row or the
   wrong cause; do not widen the predicate to make it match.

   Clearing `last_error` restarts the repair window, which is what you want after
   a fix. Replay is safe: the row hits the reservation claim gate, sees the prior
   charge, and only retries the index — it will not double-charge.
3. Confirm the row reached `done` and the request appears in the workspace's
   activity view.

### <a id="key-usage-unbooked"></a>Key usage unbooked

A settle books its amount twice: to the workspace's credit ledger and to the
key's own usage counters (`tr_key_limit`, one row per shard). The app writes a
key's counter row in the same transaction as the key, so a key with no counter
row at any shard is a key record that reached storage some other way: legacy
data, a cleanup script, or a direct write.

**Alert `TR Settle: key usage unbooked`** (`infra/key_usage_alerts.tf`). A
settle found a zero key hold with usage to book and no counter row for the key
at any shard. It completed: the workspace was charged the usual amount, nothing
was written to `tr_key_limit`, and one WARNING
`metric=key_usage_unbooked_total value=1 key_hash=... shard=... actual_micro=... book_to_byok=...`
was written after the commit. Money is correct. What is missing is the key's
own usage count.

The line has two forms, and the alert matches both. An API service writes it in
full, with the key hash and the amount. The settle drain worker, which applies
settles taken from the outbox, writes content-free lines only
(`services/settle_drain_observability.py`), so there the same event reads
`WARNING trusted_router.storage_gcp_authorize metric=key_usage_unbooked_total logger=trusted_router.storage_gcp_authorize level=WARNING exception_class=none`:
no key hash and no amount. Read the lines; `service_name` tells the two apart:

```bash
gcloud logging read 'resource.type="cloud_run_revision" AND textPayload:"WARNING trusted_router.storage_gcp_authorize metric=key_usage_unbooked_total "' \
  --project=quill-cloud-proxy --freshness=2h --limit=50 \
  --format='value(timestamp,resource.labels.service_name,textPayload)'
```

A worker line names no key by design. Its settle usually belongs to a request
that finished in the seconds before the line; a retried, parked or re-armed
row can be much older, and the worker's `async_drain.completed
latency_seconds=... ref=...` line written next to it gives the row's age. List
the keys whose requests finished at that time from request analytics, and read
each one's counter rows with the `tr_key_limit` statement below. The key with
no rows is the one.

Then find out where the key came from before anything else. Every line is a
key that serves traffic without the app having written it, so treat it as a
possible unauthorized record until its origin is known. A key with only window
limits and no counter rows also runs with those limits unenforced, and a
configuration update of such a key fails (`configured tr_key_limit usage shard
set is incomplete`), so the key is disabled or replaced, not edited.

**Dead settle rows whose `last_error` starts `RuntimeError: key usage booking
failed`.** The settle could book the key's usage at neither the recorded shard
nor shard zero. Read the key's counters by primary-key prefix, with the
`key_hash` the error names:

```bash
gcloud spanner databases execute-sql trusted-router \
  --instance=trusted-router-nam6 --project=quill-cloud-proxy --priority=low \
  --sql="SELECT shard FROM tr_key_limit WHERE key_hash='<key_hash>'"
```

- **Rows at another shard.** The error is still raised on every build and the
  row stays dead. This is manual review of the key's shard set; no re-arm
  applies until its counters are repaired.
- **No rows.** A build before the missing-counter fix raised here too, and its
  rows went dead. A build with the fix completes such a settle and writes the
  line above. Rows already dead stay dead; nothing re-arms them on its own.

To re-arm a row of the second kind, after the fixed build serves every region
and the settle drain worker, and after the key's origin is known:

```bash
gcloud spanner databases execute-sql trusted-router \
  --instance=trusted-router-nam6 --project=quill-cloud-proxy \
  --sql="UPDATE tr_settle_outbox SET status='pending', next_attempt_at=CURRENT_TIMESTAMP(),
         lease_owner=NULL, leased_until=NULL, last_error=NULL
         WHERE authorization_id='<authorization_id>' AND intent_kind='settle'
         AND status='dead'
         AND STARTS_WITH(last_error, 'RuntimeError: key usage booking failed reservation_id=')"
```

The `last_error` predicate scopes the re-arm to this cause, as the activity
repair's does to its own. If the statement reports 0 rows updated, you have the
wrong row or the wrong cause; do not widen the predicate to make it match. The
replay charges the workspace the row's frozen amount once (the reservation
claim gate refuses a second charge), and the worker writes its form of the
unbooked line. Confirm the row reached `done`, and keep watching until it
does. The statement leaves `attempts` where it was, at the maximum, so a row
re-armed while another shard has counters, or on a build without the fix,
fails once and is dead again. A dead row is unresolved exactly as a pending one
is: async settle admission stays closed for every workspace until the row is
resolved.

Monitoring signals:

App log routing is a trap here, so know it exactly. INFO settle-outbox lines
such as `reaped N expired reservations` and `recovered settle charge` do ship
to Axiom via the scoped `trusted_router.*` package logger
(`TR_AXIOM_LOG_LEVEL`, default INFO), so on-call can search for them there.
`init_axiom()` lowers only the package logger and leaves root at uvicorn's
WARNING. Third-party INFO still does not ship because it gates on root's
WARNING. The same package records also reach Cloud Logging: the package
logger owns a stderr console handler (`_configure_application_logging` in
`main.py`), and Cloud Run keeps each line as `textPayload`, rendered
`LEVEL logger message`. Search either place (`TR_AXIOM_DATASET=trusted-router-logs`
in Axiom). The settle drain worker is the exception on both counts: it sets up
no Axiom handler, and in Cloud Logging every record from a logger other than
its own is rewritten to `logger=... level=... exception_class=...` before it is
written, with a counted metric's name kept in front
(`services/settle_drain_observability.py`). Judge reap/drain health by state,
never by log lines. This reads at most 200 rows via `tr_reservation_by_expiry`;
never count the whole table:

```bash
gcloud spanner databases execute-sql trusted-router \
  --instance=trusted-router-nam6 --project=quill-cloud-proxy \
  --sql="SELECT COUNT(*) expired_open, MIN(expires_at) oldest FROM (
         SELECT expires_at FROM tr_reservation@{FORCE_INDEX=tr_reservation_by_expiry}
         WHERE settled=false AND expires_at < CURRENT_TIMESTAMP()
         ORDER BY expires_at, reservation_id LIMIT 200)"
```

`expired_open` should trend to near zero and stay there (200 means at least 200).
New expirations from abandoned requests are reclaimed within a few ticks; a hold
with a `pending` or `dead` intent stays, and waits for its intent.

`expired_open` covers both unleased and leased holds. Read `gateway.reaped` for
unleased holds and `fastpath leased reap reconciled` (including `not_reached`) for
leased holds. The `fastpath.leased_reap_overdue` alert fires once the leased pass
reads a lease that has kept a hold open too long, so an unreached row stays silent
until a pass reaches it.

Drain tick latency in request logs is a health signal for the work done before
the answer: the outbox and the unleased holds. ~0.1s means nothing to do; 15-40s
means it is actively reaping a backlog, one claim transaction per reaped hold.
Sustained 40s+ ticks with `expired_open` not falling means investigate for a
silent per-row failure. The leased pass runs after the answer and shows in no
latency: read its `fastpath leased reap reconciled` line.

A persistently large `reaped` count means upstream abandonment (enclave crashes
or client disconnects before settle); investigate the enclave, not the drain.

Rollback normally by reverting the `TR_SETTLE_OUTBOX_ENABLED=true` line in
`scripts/deploy/rollout.sh` and merging. The pipeline redeploys flag-off; the
settle path is byte-identical. A normal merge never deploys cold regions: if
the cold-region dispatch was run for the flip, run
`gh workflow run deploy.yml -f deploy_cold_regions=true` again after the
revert merge's hot-region rollout completes so cold regions also return to
flag-off.

Emergency rollback in the same minute: move traffic to the previous pinned
revision in every affected region, then pause the scheduler. A revision without
the network tag `tr-fastpath-client` cannot reach the fast path's nodes, and its
leased calls time out. `docs/runbooks/fastpath-deploy.md`, "The nodes' internal
port", says how to see the tag, and how to open the port first where it is
missing:

```bash
gcloud run services update-traffic trusted-router --region=<r> \
  --to-revisions=<previous-pinned-revision>=100 --project=quill-cloud-proxy
gcloud scheduler jobs pause trusted-router-settle-outbox-drain \
  --location=us-central1 --project=quill-cloud-proxy
```

Find the previous pinned revision with `gcloud run revisions list`. Pending
and dead rows left behind keep their holds frozen; they are safe and resolve on
the next flip or via `release_approved`.

### <a id="holds-released-without-a-terminal"></a>Holds released without a terminal

Every gateway request ends in a settle or a refund. A hold with neither is
released by the reaper at the reservation's expiry, two hours after the
authorization, with nothing booked. Each one is nearly always a gateway exit
that authorized and then sent no terminal. Until the release the customer's
credit is locked: a small balance can be held whole by a handful of stranded
requests, and its later requests are refused. A leased hold is ended by its
lease; the background leased pass asks the lease what became of it, and counts
one that the lease refunded, released, or reaped with no heartbeat of its own
(`SnapshotSeq` 0, whatever the row holds) the same way.

The drain writes one WARNING line for each hold released, naming the counter
and nothing else (no workspace, key, authorization or amount):

`WARNING trusted_router.services.settle_outbox_drain metric=gateway_hold_released_expired_total `

**Alert `TR Holds: released at expiry`** (`infra/hold_release_alerts.tf`)
notifies at most once an hour while lines keep coming. The count of holds is
the log-based metric `gateway_hold_release_expired`. Expect tens a week
today; the policy notifies on them on purpose, since each kept a customer's
money held until it expired (two hours after the authorization, or for a
leased hold once its lease had ended, which can be a little later), and the
count should fall to none as the gateway's exits are fixed.

What is not notified: a hold whose authorization has the tag
`purpose=synthetic_monitoring`. Our own synthetic monitor's calls carry it: no
customer waited, and the monitor's own checks report a failed call. A customer
who sets the same tag on their own calls silences the email for their own holds
only. The drain writes a tagged hold as
`metric=gateway_hold_released_expired_synthetic_total`, which the log-based
metric `gateway_hold_release_expired_synthetic` counts and no alert reads;
`gateway.reaped` (for unleased holds) and the burst alert count it as any other. A hold whose tag
cannot be read is notified.

What is counted: holds given back with nothing booked. An unleased stream that
had started (heartbeats on its row) and then lost its gateway is ended by the
reaper at its last heartbeat's snapshot and charged that snapshot; it is not
counted here, and the reaper's own line says how many
(`gateway.reaped ... snapshot_bookings=N`). A leased row, started or not,
counts here and toward the burst alert (not in `gateway.reaped`) when its lease
ended it with nothing booked (a refund, a release, or a reap at snapshot
sequence 0), and does not when the lease reaped it at a later snapshot,
whatever that cost; that one is in `fastpath leased reap reconciled`, not in
`snapshot_bookings`.

What to do: find the gateway exit. One is known: a second try that ended
after its gateway had stopped waiting (docs/spanner-reliability.md, "A reserve
ends when its gateway stops waiting"), as a gateway that does not send
`X-TR-Time-Left-Ms` leaves it. Its rows were not `started`, their reason is
`route`, and two hours before, authorizes of the same workspace were answered
503 after 20 seconds. Compare that with the rows released before calling it
the cause. The line names no customer on purpose, so
start from the class of the released rows, an aggregate over the last hour by
the reservation's terminal index (never a table read; tagged holds are in it
too):

```bash
gcloud spanner databases execute-sql trusted-router \
  --instance=trusted-router-nam6 --project=quill-cloud-proxy --priority=low \
  --sql="SELECT IFNULL(JSON_VALUE(a.payload,'\$.stage_d_reason'),'null') reason,
         a.started_at IS NOT NULL started, COUNT(*) n
         FROM tr_reservation@{FORCE_INDEX=tr_reservation_by_terminal} r
         JOIN tr_gateway_authorization a ON a.authorization_id = r.authorization_id
         WHERE r.settled=true AND r.actual_micro=0
           AND r.terminal_at > TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL 1 HOUR)
           AND a.finalization_outcome='refunded'
           AND TIMESTAMP_DIFF(r.terminal_at, r.created_at, SECOND) >= 7000
         GROUP BY 1,2"
```

`reason=ok` with `started=false` is a stream that died between its authorize
and its provider's first byte (2026-11: a request rejected while it was being
translated, after its authorize, with no refund). `not_streaming` is a request
that does not stream; the other reasons say why a request was outside the
heartbeat class (for example its service tier or its boot) and can be streams
too. Then read the gateway's logs
for requests that answered an error after `authorize` with no `refund` line,
and fix the exit in quill-cloud-proxy. A burst of 20 or more in one tick of
the drain, unleased and leased holds together, also raises
`ALERT gateway reaper burst`, once the leased holds' pass has ended. Its
amounts are both kinds' together; `gateway.reaped` has the unleased ones'
alone. A burst of leased holds only reports `released_hold_micro=0`: read its
count.

---

## <a id="credit-ledger"></a>Credit ledger operations (single typed book)

As of 2026-07 the JSON credit ledger is **retired**. Money lives in exactly one
book: the typed Spanner tables `tr_credit_balance` (workspace credit, keyed
`(workspace_id, shard)`) and `tr_key_limit` (per-key spend caps + usage, keyed
`(key_hash, shard)`), written only by conditional DML (reserve/release/finalize/
rebalance). The JSON `credit` / `api_key` entities in `tr_entities` are
**metadata only** now (auto-refill config, Stripe ids, key name/flags) — their
old money fields are stale and must never be read for money. There is no mirror,
no `backsync`, no dual-book `compare`, and no rollback-to-legacy: emergency
rollback is redeploying the previous revision (the typed book is authoritative
across the flip).

**Inspect a workspace's live balance** (sums all active shards):

```bash
gcloud spanner databases execute-sql trusted-router \
  --instance=trusted-router-nam6 --project=quill-cloud-proxy \
  --sql="SELECT SUM(total_credits) credits, SUM(total_usage) usage,
         SUM(reserved) reserved, SUM(total_credits-total_usage-reserved) available
         FROM tr_credit_balance WHERE workspace_id='<ws>'"
```

Never read money from the JSON `credit` row. App and operator money reads go
through `live_credit_summary`, which reads `tr_credit_balance` in production and
fails closed if the configured typed shard set is incomplete.

**The two standing tripwires (kept when the reconcile tooling was deleted):**

- `audit_typed_invariants` — the daily audit (`.github/workflows/typed-audit.yml`,
  11:43 UTC; a failing run alerts). It is now purely typed-INTERNAL: `reserved`
  equals the sum of that workspace/key's open typed-origin holds (both
  directions — it also flags an orphan open-hold group with no typed row), and
  `reserved >= 0`. Its usage arm requires the lifetime counter to cover all
  retained bookings and flags bookings with no typed balance. Terminal request
  rows expire after 30 days, so a positive lifetime-counter remainder is
  reported as partial history coverage, not a violation and never a reason to
  lower `total_usage`. It does NOT compare against JSON (that book is dead), so
  a stale JSON total can never false-alarm it. A hard failure means real drift
  between typed counters and retained holds/bookings — investigate, do not just
  re-run.
- `repair_typed_reserved` — the fix for a drifted `reserved` (e.g. holds the
  reaper freed without decrementing under some past bug). Recomputes `reserved`
  from live open holds. Run read-only/dry first, then `--apply`. It still refuses
  nonzero-shard rows it can't reconcile — do not force it.

**Grant credit**: use `scripts/grant_credit.py` or the Stripe webhook path. Both
go typed-direct (`credit_workspace_typed_direct`) and are idempotent on a
`stripe_event` row, distributing the delta across active shards. The operator
command is dry-run-first and reports the authoritative available balance:

```bash
uv run python scripts/grant_credit.py \
  --email user@example.com --amount 100 \
  --event-id manual_grant_YYYY_MM_DD_reason --apply
```

Do not hand-write `tr_credit_balance`.

**Sealed batch compensation**: `scripts/sealed_batch_compensation.py` gives
back, on the request of a sealed batch job's owner, what the job's items took
from the workspace's credits. It applies in two cases:

- the gateway gave up a sealed job with its key, so nobody can read its answers:
  every charge made for the job. Pass `--count` with the number of requests in it.
- stored answers of a finished job are errors although their items were charged:
  those items' charges. Pass `--index` for each of them, counted from 0. A long
  list goes into a file, one `--index=<index>` a line, that is passed as `@<file>`.

Settle this with the owner first, and keep it with the request:

1. The request comes from the workspace's owner, from the address the owner signs
   in with. The owner names the workspace and the batch id.
2. For a job given up, the owner reads it again an hour or more after it first
   answered `410 sealing_key_lost`, and gets the same answer. Both reads are made
   within 28 days after the job was sent. An instance that comes back can still
   finish such a job shortly after it was given up. A finished job's answers can be
   read for those 28 days, and nothing goes back for the whole of it. Later the
   same `410` proves nothing, because what a finished job stored may be deleted. If
   either read comes too late, also because the first one came in the last hour, an
   amount is agreed instead.
3. The number of requests comes from the owner's own list of them or from the
   client's job file. The ledger does not hold it. The tool refuses a count when
   one of the next 20 items has an authorization, which catches most counts that
   are too low and not all. If the number is not known, pass 50000, the largest
   batch.
4. For errors, the owner names every item at once, and the owner's word is
   accepted: the answers are sealed, so nobody else can say which one is an error.

The tool looks for the job's charges in that workspace alone, so they can only go
back to the workspace that paid them. It reads each item's authorization by the
item's idempotency key, `tr-batch:<batch id>:<index>`, under the owner's API key:
lookups by key, never a scan. It reports the item as held but not settled, or as
settled with the amount it took from credits. An item that ran on the customer's
own provider key took only the fee of a scanned request, or nothing, though its
record names a cost. The tool finds the owner's key by looking up the first 20 of
the items under each of the workspace's keys, disabled and expired ones included,
and the first item that has an authorization decides. It refuses when none has one,
or when that item has one under more than one key. `--key-hash` names the key
instead, by the `hash` that the key routes give for it, and is the only way to name
a deleted one. Run the command without `--apply` first and review what it prints,
then again with `--apply`, and keep what both printed with the request:

```bash
uv run python scripts/sealed_batch_compensation.py \
  --workspace-id <workspace id> --batch-id <batch id> --count <requests>
uv run python scripts/sealed_batch_compensation.py \
  --workspace-id <workspace id> --batch-id <batch id> --count <requests> --apply
```

The charges go back in one operator grant, which is the job's first. `--apply` is
refused for them, and nothing is written, in these cases:

- The job had a grant before. Every run shows first what each earlier one gave
  this workspace.
- One of the items is held but not settled. If it stays held for more than a day,
  look into its reservation instead of running the tool again.
- An item named by `--index` has no authorization: it was never charged, or its
  record is deleted.
- For a whole job, an item was authorized less than an hour ago.
- For a whole job, an item has no authorization and the last one that was found is
  more than 28 days old. Records are deleted from 30 days after they settle, so
  this job's may be incomplete, and a grant for the rest would stand for all of it.

What does not go back that way is agreed with the customer: an item that the claim
left out, one whose record is deleted, a job of which nothing is found any more, a
deleted key whose hash nobody has, a `410` that was read too late, a charge that
settled after the grant. The same command gives the agreed amount back, as the
job's next grant. `--after` is the number of grants that the job had before, and is
left out for its first:

```bash
uv run python scripts/sealed_batch_compensation.py \
  --workspace-id <workspace id> --batch-id <batch id> --agreed-amount <USD> --after <N>
```

The tool checks an agreed amount against no item and against no earlier grant. So
settle this before `--apply`, and keep it with the request too:

1. Why the job is this workspace's. Nothing in the ledger confirms it when no item
   is found. A grant that went to a wrong workspace is not counted in the right
   one, which gets its own all the same: keep a note of it with the request.
2. What the amount stands for, item by item where that is known. As long as an
   item's record exists, the dry run with `--index` shows what it took, or that it
   is held, with `--key-hash` for a deleted key. An item that is held is not part of
   the amount: what it takes once it settles goes back in another grant.
3. What the earlier grants of the job stood for, from what was kept of them. What
   one of them covered is not paid again.

An amount above the usage that is booked to the workspace is refused. A charge can be
booked some minutes after its item settled: run the command again then.

One person works on a request at a time. The grants of a job to its workspace are
numbered from 1, in their event ids
`sealed_batch_compensation:<workspace id>:<batch id>:<number>`, and the ledger takes
each number once, so the same command never makes two grants. After an `--apply` that
was cut off, run the same command again: it makes the grant, or it is refused because
the ledger has it, and shows what it gave. When it no longer finds the charges, go on
with an agreed amount.

A workspace that was deleted in the meantime is not found, and nothing goes back
while it is deleted. A grant to another one instead would leave what the deleted one
owes. When its owner wants it back, restore it with the store's
`update_workspace(<workspace id>, deleted=False)` and run the command again: its
earlier grants still count. The store refuses that when the owner has as many
workspaces as `TR_MAX_WORKSPACES_PER_OWNER` allows. The claim stays open then, until
the owner has deleted one of their choice, or, when they need them all, until the
service's operator agrees to restore it with that setting one higher in this one
process. The setting has a largest value of its own: where it cannot go higher, the
claim stays open and the operator settles it with the owner. Never delete a workspace
for them.

A grant does not count toward the lifetime top-up and does not change the key's own
spend limit. It repays what the workspace owes first, so the available balance can
grow by less than the grant.

The reads are made one after another, a few for each item, and nothing is written
before the last one. A job of the largest size takes hours from a workstation, and
an interrupted run can be started again.

**Sealed Pool order compensation**: the same script gives back what the order of a
sealed Pool job was charged, on the request of the job's owner. Such a job's id is
`batch_pool_` and 32 hex digits. The exchange's book charges an order by portions, each
as a whole, so the ledger does not say what one item cost. There are two claims:

- Errors. Answers that can be read are errors although their items were charged. The
  owner names each of these items by its index, counted from 0. One amount is agreed
  for all of them, also when nobody knows in which portion an item was. Nobody opens
  anything that is stored for the job. Pass `--agreed-amount`.
- The whole order. The owner could use no answer in the time for reading. Pass
  `--whole-order`: all that is left of what the order was charged goes back. There are
  three reasons for this claim:
  - The job's key was lost. The owner reads the job, and again an hour or more later,
    and both reads are answered `410 sealing_key_lost`. Both are made within the time
    for reading. Later the same `410` proves nothing, because what a finished job
    stored may be deleted.
  - A stored answer that the job's summary names is gone for good. One read that broke
    off does not show that.
  - The results were there to be read only when the time for reading was over, whatever
    time the summary gives.

  When a read came too late to show the reason, an amount is agreed instead.

A claim is made within a year after the batch's create time. The results can be read
until 25 days after the batch's summary was made, or after its hard end if that is
earlier. The hard end is the create time plus the order's `finish_within` plus 25 hours.
It counts too when there is no summary, as for a job whose key was lost.

The command cannot tell which job it is: neither the ledger nor the book tells a sealed
Pool job from another one, and nothing goes back this way for one that is not sealed.
Either of these shows that the batch is sealed, and the order is its own:

- The batch as the API shows it to its owner, while it can be read: `sealed` is `true`,
  and `id` is the batch id that the owner named. Until the batch has ended, `order_id`
  in its `pool` block is that id without `batch_`.
- The values of `header` and `enc` in the client's job file. The owner sends these two
  and never the file, which can hold the key that opens the answers. They are not
  secret, and a sealed batch's id is made from them, so these lines print its 32 digits.
  The digits of another job's id are drawn at random, and no such values give them:

```bash
python3 - '<header>' '<enc>' <<'EOF'
import base64, hashlib, sys
values = [base64.b64decode(value, validate=True) for value in sys.argv[1:]]
fields = b"".join(len(value).to_bytes(4, "big") + value for value in values)
print(hashlib.sha256(b"trustedrouter-sealed-v1/batch-id\0" + fields).hexdigest()[:32])
EOF
```

The id of the book and its state are in the line that the fence's `status` prints ("The
fence", below), as `book_id` and what follows it:

```bash
gcloud run jobs execute trusted-router-pool-round \
  --project=quill-cloud-proxy --region=us-central1 --wait \
  --args=-m,trusted_router.token_auction.fence_cli,status
gcloud logging read \
  'resource.type="cloud_run_job" AND resource.labels.job_name="trusted-router-pool-round" AND "auction_fence.status"' \
  --project=quill-cloud-proxy --freshness=10m --limit=1 --format='value(timestamp,textPayload)'
```

One person at a time works on the claims of an order. Every claim takes these steps:

1. Take the claim. The request comes from the workspace's owner, as in point 1 above.
   Write down at once:
   - the date and time of the claim, with the time zone;
   - the owner, the workspace, the batch id, and how the batch was checked;
   - the batch's create time: `created_at` of the batch as the API shows it, which is in
     `final` once the batch has ended. When the batch cannot be read any more, the
     answer to the create has it, if the owner kept that. The client's job file has none;
   - the items, or the reason for the whole order;
   - the id of the book, and the order's hold with its time. The command shows the hold
     without `--apply`, also when the order is not final or the workspace is deleted.

   The hold's time is only a bound: the create came before it, by about an hour at most.
   When nothing better is known and the hour matters, the claim counts as in time, and
   so does a read near the hard end.

   The ledger deletes a hold after 400 days, and it does not say for which items an
   amount went back. Only the records of the claims do. So keep all of them for an order
   until a year after its hold, the last day on which a claim can count as in time, and
   until its last claim is settled if that is later.
2. Find the items that are left. Go through every claim of this order in the record,
   paid and waiting, and take out what they cover. Each grant that the command lists
   belongs to one of these claims. When one has no claim in the record, this claim waits
   until it is known what that grant was for. Write down the items that are left, the
   amount and the number of the grant together. The grants of an order are numbered from
   1: take the lowest number that no grant has yet, as the command lists them, and no
   other claim.
3. Make the dry run when the claims with lower numbers are paid or withdrawn. It has
   exactly the options that will be applied, but no `--apply`. `--after` is the number of
   grants before this one, so one less than its number, and is left out for the first.
   After any change, make the dry run again.
4. Run `status` again right before each `--apply`, a repeat too, and read the new line of
   this book. The claim waits when that job failed, whatever it printed, and when the line
   has a `stopped_at`, a `ledger_mark` above its `book_mark`, `null` for `book_mark`,
   `ledger_mark` or `rounds_paused`, or rounds that are paused for a reason that nobody
   knows. "After a restore", below, says why.
5. Run the same command with `--apply`, and keep what it printed with the record.

```bash
uv run python scripts/sealed_batch_compensation.py \
  --workspace-id <workspace id> --batch-id <batch id> --book-id <book id> \
  --agreed-amount <USD> --after <N>
uv run python scripts/sealed_batch_compensation.py \
  --workspace-id <workspace id> --batch-id <batch id> --book-id <book id> \
  --whole-order --after <N>
```

`--help` explains these options when it comes with a Pool job's `--batch-id`.

What the order was charged is its hold less its release. The book makes the release
once, when the order is final: it has ended, and nothing more can be charged to it. The
ledger gets it after every charge. As long as there is none, the command refuses and the
claim waits: the order is not final yet, or its release is still on its way.

Only an order that was charged its whole hold never gets a release, because a release of
nothing leaves no row. When the release stays away, look the order up in one of two
places:

- The log line `auction_ledger.applied` with `kind=release` and the order's `order_id`.
  The search is in step 5 of "Going live", below: add `AND "<order id>"` to its filter,
  and give it a longer `--freshness`. When it says `amount_microdollars=0`, nothing was
  released.
- The order's page in the owner's console, under Pool orders. It shows `Released` only
  once the order is final, and `Released: $0.00` says the same. Any other amount is
  still on its way to the ledger.

When one of them shows it, and only then, add `--nothing-was-released`, and note in the
record who looked and where. The command refuses the option for an order that has a
release.

One command makes one grant, for all items of the claim: it is paid as a whole or not at
all. The grant's number, which its event id ends with, belongs to the claim. Every repeat
has the same `--after`, and the ledger takes each number once. So a repeat cannot pay the
claim twice, and a lost answer is never a reason for a new number.

The command is refused when the order had other grants than `--after` says. So `--apply`
pays the total that the dry run showed: a hold, a release and a grant never change, and a
grant that somebody else made in between is a refusal. All that goes back for an order is
at most what it was charged, however two commands are timed. The usage that is booked to
the workspace is no limit here, unlike for an amount agreed for a managed job: an order's
charges are no part of it.

After a refusal, or an `--apply` that was cut off:

- When an `--apply` was cut off, or its answer was lost, go on with step 4 and the same
  command. It makes the grant, or it is refused because the ledger has it, and shows what
  it gave. Then the claim is paid.
- When the grant under the claim's number is another claim's, as the record of that one
  shows, this claim is not paid yet. Go back to step 2 for the next number.
- When the order had fewer grants than `--after` says, a claim with a lower number is not
  paid yet, and comes first. If it was withdrawn, this claim takes its number.
- When less is left of the charge than was agreed, agree on another amount. When nothing
  is left, everything has gone back.
- When a row of the ledger is not what it should be, the command names it. Find out how
  it came there before anything goes back.
- When the ledger has no hold for the order, check the three ids. When the claim came in
  time and its record has a hold that is more than 400 days old, pass that hold:
  `--recorded-hold <USD>@<time>`, with the time as the record has it, as in
  `2026-12-24T10:15:00Z`. The command takes it only when the ledger has none and that
  time is at least 400 days ago. A marker of the hold stays in the ledger, and the
  command checks the three ids and the time with it. The amount is taken from the record
  as it is.

What is said above of a deleted workspace, of the lifetime top-up and of what the
workspace owes holds for these grants too.

**Retired JSON-field cleanup**: `scripts/cleanup_legacy_credit_json.py` verifies
the typed invariant and every configured shard before removing the three stale
money keys. It preserves the credit row's Stripe, auto-refill, shard, and future
metadata. Run once without flags, review, then run with `--apply`. Re-running is
idempotent.

**Legacy retention backfill** (issue #357): `tr_reservation` rows written before
`terminal_at` arming shipped have it NULL, and Spanner's
`ROW DELETION POLICY (OLDER_THAN(terminal_at, INTERVAL 30 DAY))` never deletes a
NULL-timestamp row — as of 2026-07-30 that was 1.17M settled rows (~97% of the
settled table) permanently exempt from the TTL. One-off, idempotent repair:

```bash
PYTHONPATH=src uv run python scripts/backfill_reservation_terminal_at.py
```

reports candidates / guard-excluded counts (dry run); add `--apply` to arm
`terminal_at = now` in batches (`--batch`, default 5000). Two predicates in the
UPDATE are load-bearing and must never be widened: `settled` (an open hold must
NEVER get a TTL fuse — the reaper owns its lifecycle) and the
`NOT EXISTS (... tr_settle_outbox ... status IN ('pending','dead'))` guard (a
frozen intent's evidence must not age out under it; the script reports such rows
as excluded and stops rather than spinning). Backfilled rows age out ~30 days
after the run. Run it off the deploy path in a low-traffic window — bulk DML
overlapping a rolling deploy produces the
[Aborted/wounded burst](#authorize-deadlock-burst). Safe to re-run any time;
once the debt drains the candidate count stays ~0 because steady-state arming
is structural.

---

## <a id="authorize-deadlock-burst"></a>Sentry "Aborted ... deadlock/wounded" burst on gateway authorize

Symptom: Sentry issues on `gateway_authorize` / `gateway_settle` /
`authorize_atomic` with Spanner messages like "Deadlock with higher priority
transaction" or "wounded by a higher priority transaction", in a burst. Each
event is one request whose retry loop exhausted its 20s wall-clock budget
(`TXN_BUDGET_SECONDS`, well under the 30s enclave HTTP timeout). Scattered
singles are retry-tail noise; bursts deserve triage.

Note (2026-07): the client impact of these is now a retryable **503 +
`Retry-After`**, not a 500 — a global `Aborted` handler maps the exhausted
transaction to `service_unavailable`, and the enclave's settlement-retry queue
absorbs the settle side. The Sentry `Aborted` groups (`QUILL-ROUTER-8/K/D/E/H`)
are marked resolved and will auto-reopen as *regressed* if the handler ever
stops catching one — so a NEW unhandled `Aborted` 500 means the handler
regressed, not just contention.

1. Check for operational churn first. Was a deploy rolling, or was DDL being
   applied? Schema changes wound in-flight read-write transactions. Receipt:
   the 2026-07-04 21:25-21:31 UTC burst was `migrate_typed_counters.sh` DDL
   applied while the Increment-4 deploy was still rolling. Rule: apply
   operator DDL only when no deploy is in flight, in a low-traffic window, and
   expect a brief Aborted blip even then. Pre-announce it so the page does not
   stall the rollout.

2. If there is no churn, it is almost certainly one hot tenant. The Sentry
   message names the conflict row:
   `conflict on keys with prefix [<workspace_id>,0] ... tr_credit_balance` or
   `[<key_hash>,0] ... tr_key_limit`. Every concurrent request from one tenant
   serializes on those two shard-0 singleton rows.

3. Profile the tenant read-only:

   ```bash
   gcloud spanner databases execute-sql trusted-router \
     --instance=trusted-router-nam6 --project=quill-cloud-proxy \
     --sql="SELECT workspace_id, COUNTIF(settled=false) open_holds, COUNT(*) total
            FROM tr_reservation WHERE key_hash='<key_hash>' GROUP BY 1"
   ```

   Also inspect the `tr_key_limit` / `tr_credit_balance` shard rows for
   reserved/usage on the named `<key_hash>` and `<workspace_id>`.

4. Stop any in-progress rollout and measure the full customer-facing burst.
   Do not assume the enclave absorbed it. Receipt: on 2026-08-20 one capped
   key generated a shard-zero retry storm with 1,667 billing-path 503s across
   four regions in 18 minutes even though Cloud Run readiness stayed green.
   Restarting Cloud Run does not repair a hot Spanner row. Rollback only when
   the regional billing gate ties failures to a new revision; otherwise move
   directly to the guarded online split and verify the affected customer's
   subsequent authorize/settle results.

Structural fix if a tenant does this chronically: **shard spreading is now
operable** (as of the 2026-07 credit/key row-sharding work). A hot workspace's
credit and per-key-usage rows can be split across N sub-ledgers via the guarded
operator (`.github/workflows/reshard-billing-workspace.yml` →
`scripts/shard_workspace.py`, two-phase pause → drain → atomic transition →
unpause; requires an explicit `--apply`). The authorize reject path also does a
lock-free precheck + bounded repair so no-move verdicts no longer take
whole-shard-set write locks. Do NOT hand-set shard columns; always go through
the operator. Exact lifetime key caps are escrowed across those rows while
retaining the precise global limit; a large fragmented hold uses one atomic
cold-path rebalance. Before activating spreading on any workspace, confirm the
credit-shard rebalance and exact-cap escrow fixes are deployed. A negative
per-shard headroom from an overage settle must return a clean 402, never a
`_RebalanceInvariantError` 500.

---

## <a id="reshard-interrupted"></a>One workspace 503s "Workspace billing is paused" (interrupted reshard)

Symptom: every request from exactly ONE workspace returns
`503 Workspace billing is paused` with `Retry-After: 30`, while every other
tenant is healthy. Key creation for that workspace fails the same way
(`assert_workspace_billing_active` guards authorize/validate and every
key-minting path). Settle is deliberately NOT guarded, so in-flight work still
finalizes rather than stranding money. It does not follow that holds always
reach zero — see the frozen-hold case below.

The near-certain cause is a **reshard that ran `prepare --apply` but never
reached `finish`**: the runner died, the workflow was cancelled, or the operator
walked away. Once `prepare --apply` has paused the workspace, every subsequent
exit — success and failure alike — leaves it paused on purpose. This is
fail-safe, not a bug: an unverified shard set must not take live traffic. (A
dry run, without `--apply`, returns before pausing and cannot cause this.)

Confirm the cause before touching anything. The pause reason names it:

```bash
gcloud spanner databases execute-sql trusted-router \
  --instance=trusted-router-nam6 --project=quill-cloud-proxy \
  --sql="SELECT body FROM tr_entities WHERE kind='workspace' AND id='<workspace_id>'"
```

`body` is the workspace JSON; read its `billing_paused` and
`billing_pause_reason` fields. `"billing_pause_reason": "credit-row reshard
prepare"` is the interrupted-reshard signature. Any other reason means someone
paused this workspace for a different purpose — stop and find out why before
unpausing.

**Recovery.** Read the shard state first (read-only, safe at any time — this is
the `status` operation of `.github/workflows/reshard-billing-workspace.yml`, or
locally):

```bash
PYTHONPATH=src uv run python scripts/shard_workspace.py status --workspace <workspace_id> --shards <N>
```

`<N>` must be the SAME target shard count the interrupted run used. It prints
`current_shards`, `target_shards`, `ready`, `at_target`, `applied`, the typed
totals, open reservations, and a `BLOCKED:` line per unmet precondition, then one
line per API key. Booleans print as `True`/`False`.

**Read `at_target`, not `ready`.** `ready` only means "nothing blocks a
reshard" — a drained, healthy, paused workspace still at 1 shard is `ready=True`
against a target of 16. `at_target` is the one that says the ledger actually
adopted the target count. (`applied` is always `False` here: `status` only
inspects, it never applies.) Then:

- **`at_target=True` and `ready=True` on the credit row and every key** → the
  transition landed; only the unpause is missing. Run `finish --apply` with the
  same `--shards <N>` and the same `--preserve-open-holds` value. `finish`
  re-verifies the whole shard set and only then clears `billing_paused`,
  refusing with `ERROR: refusing to unpause; ...` if anything is unclean or not
  at the target.
- **`at_target=False`** → the transition did not complete. Re-run
  `prepare --apply` with the same arguments; it is idempotent. The usual blocker
  is open holds that had not drained, and since settle keeps running while
  paused, waiting a few minutes and re-running is normally enough. Then run
  `finish --apply`. Exit **2** means the *credit ledger* was still draining
  (retry shortly, nothing is wrong); an API-key drain blocker exits **1**, as do
  argument and workspace-resolution errors. So read the printed `BLOCKED:` lines
  rather than the exit code alone — a `wait for drain` reason on a key line is
  just as retriable as one on the credit line, despite the different code.
  So is `Pool orders booked to this key are still open`: it clears once the
  key's Pool orders end and the ledger worker applies their releases
  (`docs/design/token-auction.md`, key budgets).
- **`at_target=True` but `ready=False`** → the transition DID land and
  verification found something else wrong. Re-running `prepare` will not help;
  it re-inspects and returns the same unready status. Read the `BLOCKED:` lines
  and fix the named condition.

**If the holds never drain, stop waiting and check the settle outbox.** A
`pending` or `dead` outbox row deliberately excludes its reservation from the
reaper (`_REAP_SCAN_GUARDED_SQL`), so a frozen row pins an unsettled hold
indefinitely and `wait for drain` can never succeed on its own:

```bash
gcloud spanner databases execute-sql trusted-router \
  --instance=trusted-router-nam6 --project=quill-cloud-proxy \
  --sql="SELECT o.authorization_id, o.intent_kind, o.status, o.last_error
         FROM tr_settle_outbox o JOIN tr_reservation r
           ON r.authorization_id = o.authorization_id
         WHERE r.workspace_id='<workspace_id>' AND r.settled=false
           AND o.status IN ('pending','dead')"
```

Resolve those rows first — see
[Settle outbox](#settle-outbox) — then re-run `prepare --apply`. This is a
correctness feature, not a deadlock to force past: the hold is frozen because a
money question about it is still open.

Mutating operations need `--apply` locally, or `confirmation: APPLY` in the
workflow. They differ: locally, omitting `--apply` runs a real dry run
(`finish` without `--apply` performs the complete verification and prints
`DRY-RUN: would unpause this verified workspace` without touching the pause —
the ideal rehearsal). In the *workflow*, omitting `confirmation: APPLY` on a
mutating operation is refused outright with
`Mutation refused: type APPLY in confirmation` and exit 2 — it does not dry-run.
Dispatch `operation: status` for a read-only look via the workflow.

`finish` is the ONLY way back to serving traffic. Do not hand-clear
`billing_paused` and do not hand-set shard columns — both bypass the shard-set
verification that is the entire point of the two-phase design, and a workspace
serving on an unverified shard set can under-count spend across sub-ledgers.

One thing that looks like this but is not: the workflow serializes on
`concurrency: production-billing-workspace-reshard`, so a second dispatch waits
rather than racing a half-finished workspace — a queued run is expected, not a
symptom. Exact lifetime caps no longer pin a key to shard zero: the operator
partitions the cap into escrow sub-budgets whose sum remains the configured
limit. A capped key that still reports one shard after a 16-shard operation is
therefore incomplete and must not be unpaused by hand.

---

## <a id="dns-vendor-split"></a>DNS-vendor-split symptoms (Cloudflare vs Cloud DNS)

Cloudflare and Google Cloud DNS are both authoritative for
trustedrouter.com (Stage 4f multi-vendor design). When their record
sets drift, real-user impact looks like:

- Trust page intermittently broken (some users see the right page,
  others see a 404 / wrong content)
- Google Search Console domain verification fails
- Cloudflare emails "trustedrouter.com no longer using our nameservers"
- Some endpoints intermittently NXDOMAIN

**Diagnose**:

```bash
# Compare both vendors side by side:
for ns in ns-cloud-b1.googledomains.com dom.ns.cloudflare.com; do
  echo "=== $ns ==="
  for record in trustedrouter.com trust.trustedrouter.com www.trustedrouter.com; do
    cn=$(dig +short CNAME $record @$ns)
    a=$(dig +short A $record @$ns)
    echo "  $record: A=$a CNAME=$cn"
  done
  echo "  apex TXT: $(dig +short TXT trustedrouter.com @$ns | head -1)"
  echo "  apex NS:  $(dig +short NS trustedrouter.com @$ns | wc -l) records"
done

# Which public resolvers cache which vendor:
for r in 1.1.1.1 8.8.8.8 9.9.9.9; do
  echo "  $r → trust = $(dig +short trust.trustedrouter.com @$r | head -1)"
done
```

Both vendors should return identical answers for every record;
each vendor's apex NS should list all 6 NS (4 Google + 2 Cloudflare).
Public resolvers should all agree on every name.

---

**Fix**:

The fast one-shot path that brings Cloud DNS into sync with
Cloudflare:

```bash
cd /Users/jperla/claude/quill-cloud-proxy
gcloud config set account OPERATOR_ACCOUNT  # an account with DNS admin
bash tools/fix-trustedrouter-dns.sh
```

The durable pin (do this once after the one-shot):

```bash
cd /Users/jperla/claude/quill-cloud-proxy/tools/dns
# Follow README.md to set up env vars + import existing records.
terraform plan      # should be "No changes" once imports are clean
```

After that, all DNS changes go through `terraform apply` and both
vendors stay in sync atomically.

**Don't fix it by**:
- Removing Cloud DNS NS from the registrar (loses Stage 4f vendor
  redundancy — Cloudflare-only means Cloudflare-outage = TR-outage)
- Hand-editing one vendor and not the other (caused this in the
  first place; Terraform pin prevents recurrence)
- Setting different TTLs across vendors (cache lifetime divergence
  multiplies resolver-state randomness)

---

## Search Console / Bing Webmaster Tools

TrustedRouter should be verified in both Google Search Console and Bing
Webmaster Tools at the domain level.

Canonical crawl assets:

- `https://trustedrouter.com/robots.txt`
- `https://trustedrouter.com/sitemap.xml`
- `https://trustedrouter.com/llms.txt`
- `https://trustedrouter.com/docs/llms.txt`
- `https://trustedrouter.com/docs/llms-full.txt`
- `https://trustedrouter.com/360a02e48445d297f9612a4c3fef878b.txt`

Submit only the sitemap index, not every child sitemap:

```text
https://trustedrouter.com/sitemap.xml
```

Bing-compatible fast indexing uses IndexNow:

```text
key: 360a02e48445d297f9612a4c3fef878b
keyLocation: https://trustedrouter.com/360a02e48445d297f9612a4c3fef878b.txt
endpoint: https://api.indexnow.org/indexnow
```

If domain verification fails, diagnose DNS vendor drift before changing
application code. Google and Bing should both see the same TXT records
from Cloud DNS and Cloudflare if both are authoritative. If Bing offers
an HTML meta verification value instead of DNS, prefer DNS. Only add a
meta tag to the public templates as a temporary fallback, and remove it
after DNS verification works.

After deploys that add SEO pages:

1. Fetch `/robots.txt`, `/sitemap.xml`, and `/llms.txt`.
2. Submit changed URLs for recrawl in Bing and Google.
3. Check `/docs/llms-full.txt` still lists model/provider pages and does
   not contain secrets.
4. Follow `docs/marketing/llm-seo-opportunities.md` for Ahrefs exports
   and new page prioritization.

---

## <a id="adding-a-cloud"></a>Adding a cloud (and when it is allowed to be called done)

**Symptom this prevents:** a cloud that serves traffic, shows an all-green
status page, and records none of its operational history — because the process
that moves rows out of its outbox was never installed, and the only alarm for
that is emitted by the missing process. AWS-EU ran that way from 2026-08-02 to
2026-08-17: 470,897 undelivered rows, `activity_generations` empty, no page.

**The rule: a cloud is not in service until rows are observed moving.**

Check any cloud, from anywhere, with no credentials:

```bash
bash scripts/deploy/verify_cloud_complete.sh aws     # or azure, gcp
```

It exits non-zero until all five stages hold, each naming its own fix:

| # | Stage | Fix when it fails |
|---|---|---|
| a | in the fleet freshness registry (registered, not watched — that workflow has no schedule trigger yet) | add a `FleetAnalyticsEndpoint` in `src/trusted_router/operational_analytics_fleet.py` |
| b | `/status.json` has the `analytics` section | deploy a control plane whose status snapshot publishes `drain_lag_seconds` |
| c | `analytics.available` is true | the control plane cannot read its outbox — check its database connection |
| d | `drain_lag_seconds` under bound | the drain is stopped or behind: `bash scripts/deploy/aws_eu_clickhouse_drain_install.sh` |
| e | control-plane outbox enabled | set `TR_OPERATIONAL_ANALYTICS_OUTBOX_ENABLED=true` in that cloud's deploy script |

Stage (e) is a static read of that deploy script **in your working tree**, not
of the revision the cloud is running: it tells you what a deploy from this
checkout would set, and stages (b)–(d) are the evidence about the running
service.

**There is no way to excuse a stage.** No waiver, no exemption field, no flag,
no environment variable. A cloud that cannot be checked is NOT VERIFIED and the
run exits non-zero with the reason printed. (An earlier revision had an
`analytics_absent_reason` that waived "structural" blockers, plus the machinery
to decide which failures counted as structural. Review found bugs inside that
machinery twice, the second set introduced by the fix for the first, so it is
gone.) `TR_MAX_DRAIN_LAG_SECONDS` and `TR_STATUS_URL` are read only so the
script can tell you loudly that it is ignoring them.

Exit codes (`scripts/deploy/cloud_complete_gate.sh` turns each into the same
words for every bound script):

| code | meaning |
|---|---|
| 0 | `VERIFIED` — every stage was measured and held. The banner then says what that does *not* establish, which is that rows were seen moving |
| 5 | `NOT YET OBSERVABLE` — the page parses and carries no `analytics` section, so the question cannot be asked from outside yet. Its own code because it is the state a cloud is in before its control plane publishes the section, and the run that installs a drain hits it by construction |
| 1 | `NOT VERIFIED`, for everything else, with the reason printed: a stage failed, the page did not answer 200, the body was not the status document, the cloud is unknown, the arguments were wrong |

The AWS and Azure bring-up and control-plane scripts end by running this, so an
exit of 0 from one of them means the check passed — which is a statement about
what the check measures, not a certificate that the cloud works. Read the
banner: it lists the five stages and then says, every time, that rows moving is
not among them.

That binding is not taken on trust. Those scripts — GCP's included — are
executed end to end against a stub `PATH` in
`tests/test_deploy_script_execution.py`, which asserts each one calls the gate,
cannot exit 0 over a failing gate, runs no cloud CLI after the gate answered,
and passes both exit codes through unchanged. The one exception is
`aws_eu_clickhouse_drain_install.sh`, whose SSM-heavy middle cannot be stubbed
honestly — its tail is claimed, not proven, and `ROLLOUT_REGISTRY` says so.
Which scripts are in which list is checked for exact set equality against
`docs/storage-portability/multi-cloud-separation.md`, so a script cannot quietly
lose its behavioural coverage while the docs still call it proven.

**GCP's exempt file is `rollout.sh`, not GCP:** `rollout.sh` runs inside
`.github/workflows/deploy.yml`, and ending it here would put a fetch of
`trustedrouter.com/status.json` in the middle of deploying the cloud that serves
it — the deploy that repairs an outage would abort partway. GCP is instead
checked out of band by `scripts/deploy/verify_gcp_complete.sh`, which the
`verify-cloud-complete` job in that same workflow runs as its whole body, and
which the behavioural harness executes like every other bound script. Coverage,
exactly: every run in which the `deploy` job ran, whatever its result —
including a deploy that failed partway having already mutated production. It
does NOT cover a run that skipped `deploy`, and `migrate-schema` and
`sync-runtime-secrets` mutate production before `deploy` gets there. You can
always run it yourself, from anywhere, with no credentials:

```bash
bash scripts/deploy/verify_gcp_complete.sh
```

If a script exits non-zero it prints the exact next command; run it and re-run
the script, which is idempotent. Do not work around the exit code — that is the
failure mode this exists to stop.

**Do not read the fleet's state out of this runbook — run the gate.** A cloud
starts answering when a control plane built from the publisher is deployed to
it, and exits 5 until then. The last reading taken while editing this section
was `gcp` VERIFIED with `aws` and `azure` both at 5, and it is a note about a
moment rather than a claim about now. Azure additionally fails stage (e): it has
no operational-analytics outbox at all. See
`docs/storage-portability/multi-cloud-separation.md` §7 for the full definition
of done and the checklist for a new cloud.

**Last check that cannot be automated from outside:** once a cloud passes, look
at the count from inside it, twice, ten minutes apart:

```bash
clickhouse-client --query 'SELECT count() FROM activity_generations'
```

Two numbers, the second larger. A drained outbox and a disabled outbox both
publish `drain_lag_seconds: 0.0`; only the count tells them apart.

---

## <a id="useful-one-liners"></a>Useful one-liners

Live phala model list:
```bash
PHALA_KEY=$(grep -E "^PHALA_CONFIDENTIAL_API_KEY=" ~/.quill_cloud_keys.private | sed 's/^[^=]*=//' | tr -d '\n')
curl -sS https://api.redpill.ai/v1/models -H "Authorization: Bearer $PHALA_KEY" | jq -r '.data[].id'
unset PHALA_KEY
```

Smoke a gateway provider+model end-to-end:
```bash
SMOKE_KEY=$(gcloud --account=tr-deploy@quill-cloud-proxy.iam.gserviceaccount.com \
  secrets versions access latest \
  --secret=trustedrouter-synthetic-monitor-api-key --project=quill-cloud-proxy)
curl -sS -X POST https://api.quillrouter.com/v1/chat/completions \
  -H "Authorization: Bearer $SMOKE_KEY" -H "Content-Type: application/json" \
  -d '{"model":"<model>","messages":[{"role":"user","content":"hi"}],"max_tokens":4,"provider":{"only":["<provider>"]}}'
```

TR catalog endpoint count by provider in the deployed snapshot:
```bash
python3 -c "
import json
with open('src/trusted_router/data/openrouter_snapshot.json') as f:
    s = json.load(f)
from collections import Counter
c = Counter()
for m in s.get('models', []):
    for ep in m.get('endpoints', []):
        c[(ep.get('provider_name') or 'unknown').lower()] += 1
for prov, n in sorted(c.items(), key=lambda kv: -kv[1]):
    print(f'{prov:20s} {n}')
"
```

Per-region MIG status (GCP enclave). São Paulo’s enclave MIG is retired; its
`southamerica-east1` Cloud Run control plane remains live and deployed.
`us-west1` is the reverse: an enclave MIG with no Cloud Run control plane:
```bash
for entry in \
  us-central1:quill-enclave-mig-us \
  us-east4:quill-enclave-mig-useast4 \
  europe-west4:quill-enclave-mig-eu \
  us-west1:quill-enclave-mig-uswest1; do
  region=${entry%%:*}
  mig=${entry#*:}
  echo "=== ${region} ==="
  gcloud compute instance-groups managed describe "${mig}" \
    --region="${region}" --project=quill-cloud-proxy \
    --format='value(versions[0].instanceTemplate,targetSize,status.isStable)'
done
```

## <a id="billing-pause-gate"></a>Authorize-time billing-pause gate

`TR_SPEND_LEASE_TRUST_ELIGIBILITY_ENABLED=true` (rendered by `rollout.sh`) arms
`trust_eligibility.billing_paused_tx`: the typed and legacy authorize paths read
the workspace's billing-pause state inside their own transaction and reject a
new hold while it is paused. The setting's name predates the 2026-09 removal of
the regional-quota and spend-lease pilots. Only one other `TR_SPEND_LEASE_*`
variable is still read, `TR_SPEND_LEASE_ACCEPTED_GCP_IMAGE_DIGESTS` (rendered
empty); every `TR_REGIONAL_QUOTA_*` variable and the remaining `TR_SPEND_LEASE_*`
variables are gone, and Settings ignores them if set. The retired pilot sections
(spend-lease binding, spend-lease reconciler, ledger drain gate and worker
retirement) are in git history: `git log -- docs/runbook.md`.

## <a id="route-health-postgres"></a>Route-health reads on Postgres (AWS, Azure)

The remediator's route-quarantine detector reads recent synthetic benchmark
samples through `PostgresStore.provider_route_benchmark_samples`. Its window is
`kind` plus a range on `indexed_at`, the leading columns of `tr_entities_recent`
(kind, indexed_at, id); `record_provider_benchmark` sets `indexed_at` to the
sample's `created_at`. Before that,
benchmark rows carried no `indexed_at` and the read filtered on JSON fields
alone, so every pass read every benchmark row ever written; on AWS DSQL that
measured about 320 MB per pass (2026-09-25).

Rows written before that change have a NULL `indexed_at` and stay outside the
window until they are backfilled. After the first release that contains the
bounded read, run once per Postgres deployment, with that deployment's store
settings:

```
python -m trusted_router.provider_benchmark_backfill_cli
```

It works in pages of at most 1,000 rows, one transaction each, and logs a
checkpoint after every page. Rerunning it is safe, and `--after <id>` resumes
from a checkpoint. A row whose `created_at` does not parse, or names no instant
representable in UTC, keeps a NULL `indexed_at` and is skipped.

### Decide async settlement

A router release from before decide async support answers 400 to a decide
terminal envelope, on the async route and on the snapshot-sync retry alike.
The enclave does not fall back to the ordinary settle after that answer, so
the call fails and its hold waits for expiry. Three rules follow.

To turn it on: set the config-as-code pin `TR_ASYNC_SETTLE_DECIDE_ROUTE=true`
only once every router region already runs a release with decide async
support. A region that runs such a release with the pin still off answers
`sync_required` and takes the snapshot-sync retry at the frozen price, so the
pin itself may roll out region by region.

To turn it off: set the pin to `false`. Rows already accepted keep draining,
and snapshot-sync retries keep their frozen price.

To roll the router back past decide async support: first turn the pin off in
every region, then wait until every decide call authorized before the pin
went off has finished and until the pending decide rows have drained. The
ticket's lifetime does not bound that wait: a call that outlives its ticket
still presents it on the snapshot-sync retry. The drain worker's apply path does not read the route, so
an older drain worker applies decide rows correctly; the limit is the router.

---

## <a id="pool"></a>Pool (the token auction): first run, going live, stopping

Pool's exchange is its own PostgreSQL database: Cloud SQL instance
`exchange-pg`, database `exchange`, private address only, IAM logins. Which
service and which account reach it is in the
[design](design/token-auction.md) ("How it runs", "Where it runs"). This
section covers what a release deploys, the one-time first run, going live,
stopping, and what to watch. Each step below is a command and the proof
that it worked. No release and no job runs any of these commands.

### What a release does

One repository variable, `TR_POOL_DEPLOY`, decides, and every release reads
it afresh:

| `TR_POOL_DEPLOY` | The service (`scripts/deploy/rollout.sh`) | The rounds worker (`scripts/deploy/pool_rounds_worker.sh`) | The jobs (`scripts/deploy/pool_jobs.sh`) |
| --- | --- | --- | --- |
| unset or `0` | No Pool setting and no extra cloud call: the release as it was before Pool. | Nothing: the script makes no cloud call at all. A worker that exists stays as it is, and one that runs rounds goes on. | Nothing: the script makes no cloud call at all. |
| `dark` | The database settings, with `TR_AUCTION_ENABLED=false`: Pool stays closed. | Created or re-imaged, and idle: it runs no round. | Both jobs are created or re-imaged. The schedule is created PAUSED if it does not exist. |
| `1` | The database settings with `TR_AUCTION_ENABLED=true`, and the workspaces Pool is open to. | Created or re-imaged, and it runs a round every minute. | As `dark`. |
| anything else | The release is refused before it takes the deploy lock: nothing changes. | The script stops before any cloud call. | The script stops before any cloud call. |

The worker and the jobs are in `us-central1`, the database's region, and run
as the control service's account, the only identity with a login on the
exchange. What each of them calls a run is one minute's work. A run first
checks that the book has not been put back to an earlier moment ("The fence",
below) and that the rounds are not paused ("Stopping"), and does nothing else
when either is so or when it cannot tell. It clears each grade, then lapses
grants and drains the exchange's ledger outbox inside a 40 second budget, and
then, when pause emails are on, spends up to about 20 seconds on those owed.

- `trusted-router-pool-rounds` is the rounds worker, which runs the rounds:
  a Cloud Run service of one instance that is always up, that nothing calls
  and that no one outside the project can reach. It makes a run at the start
  of every minute. (Half a second after it, so that a run is not early by
  the database's clock, which would refuse it as a second round of the
  minute before.) It opens its connections once and keeps them, so a round
  takes a fraction of a second. A run that fails is logged, and the next
  minute has its own. After five failed runs in a row, or a run that has not
  ended after 150 seconds, the process ends and Cloud Run starts another.

- `trusted-router-pool-schema` applies the schema. Nothing schedules it and
  no release runs it: only the command in "First run" executes it (5 minute
  limit). A release does give the job the new image, but it does not create
  an index added to `schema.sql` (such as `auction_orders_open_by_owner`,
  for a buyer's open orders, or `auction_orders_open_by_grade_price`, for
  the Pool Instant floor, or `auction_orders_instant_open`, for the Instant
  orders a solo step matches together, or `auction_events_minute_tape` for
  the public minute-price history): someone has to apply it, by running
  the job again with step 4's command or by hand with the same definition.
  Running the job again is safe, but not free: it applies the whole file in
  one transaction, and a lock it takes on a table is held until that
  transaction ends. While the job waits for a lock that blocks writes,
  transactions already writing to the table go on, but new writes queue
  behind the job. Once the job has the lock, no write to the table proceeds
  until the job's transaction commits or aborts, which includes any wait for
  a lock later in the file. `CREATE INDEX IF NOT EXISTS` takes a lock that
  blocks writes to the table even when the index exists and nothing is
  built. Run the job when such a pause is acceptable. On a large table,
  build the index by hand first with `CREATE INDEX CONCURRENTLY` and the
  same definition: that takes the build out of the job, not the job's locks.
  If a concurrent build fails, check whether it left an index of that name
  marked invalid (`pg_index.indisvalid` is false). The job skips any index
  whose name exists, valid or not, so drop an invalid one with `DROP INDEX
  CONCURRENTLY` and build it again. The first run on a book made before the
  `instant` column of `auction_orders` adds that column first, in a
  transaction of its own: it needs an `ACCESS EXCLUSIVE` lock on
  `auction_orders`, which stops readers too, waits at most two seconds for
  it, and holds it only while the column is added. If it cannot get the lock
  in time the job fails and changes nothing; run it again. To build
  `auction_orders_instant_open` by hand, the column must exist first.
- `trusted-router-pool-round` makes one run and ends (150 second limit). An
  execution needs half a minute to two minutes to start, so it is the tool
  for a run by hand, and the fence's commands run in it too. It runs at
  once, for the minute it started in; only a start in the last 5 seconds of
  a minute waits, for that minute's end.
- `trusted-router-pool-round-every-minute` is the Cloud Scheduler job that
  starts the round job every minute. That is how rounds ran before there was
  a worker, and it is kept, paused, for when the worker cannot run them or
  is idle. A release creates it paused and after that never changes it,
  whatever its state. To change its definition, delete it; the next release
  recreates it, paused.

Whoever runs them, there is one round per grade per calendar minute, and the
database enforces it: the book refuses another round for a grade inside the
same calendar minute of the database's clock, whatever started the run (the
worker, the schedule, an overlap, a run by hand). No setting changes that,
and no release passes one.

A release creates the schedule in steps, because Cloud Scheduler cannot
create a job paused: at a once-a-year cadence first (`0 0 1 1 *`), then
paused, and only then at every minute. A release that could not finish
says what it left. Usually that is the schedule at the once-a-year cadence,
and the next release finishes it. That cadence does fire, once: a schedule
left `ENABLED` at it starts one round at 00:00 UTC on 1 January, so pause it
(the schedule's pause, in step 3 of "Going live") rather than leave it. Two
cases need a command:

- The message says the schedule is in a state a release cannot finish
  (`UPDATE_FAILED`, which a failed update leaves and from which a pause is
  refused), or it carries a delete command. Delete the schedule; the next
  release creates it again, paused:

  ```sh
  gcloud scheduler jobs delete trusted-router-pool-round-every-minute \
    --project=quill-cloud-proxy --location=us-central1
  ```

  Proof: after the next release, the `describe` in step 2 of "First run"
  prints `PAUSED` and `* * * * *`.

- A line starts with `CRITICAL:`. The schedule may be running every minute
  without having been resumed. Pause it with the schedule's pause in step 3
  of "Going live" below, which has its proof, and if the pause is refused,
  delete it as above.

Two more messages are about the creation itself. Both end the release
with an error:

- `could not read Cloud Scheduler job`: the release could not tell whether
  the schedule exists. It takes the schedule to be absent only when gcloud
  answers `NOT_FOUND`; a read that fails any other way, a refused
  permission included, stops the release at that point. Nothing about the
  schedule was changed and none was created. Read it with the `describe`
  in step 2 of "First run", and release again once it can be read.
- `was not confirmed`: gcloud reported the creation as failed. A creation
  can take effect and still be reported as failed, which would leave the
  schedule `ENABLED` at the once-a-year cadence, so the release tries to
  pause it and reads the state back. The message says which it found:
  - `a pause was attempted and confirmed`: the schedule exists and reads
    `PAUSED`. The next release finishes the creation.
  - `a pause was attempted and NOT confirmed`: the schedule may exist
    `ENABLED` at the once-a-year cadence, or may not exist. Read it with
    the `describe` in step 2 of "First run". If it prints `ENABLED`, pause
    it as step 3 of "Going live" does, which has its proof. If there is
    no schedule, the next release creates it.

Two runs can be alive at once: the worker's and the job's, two executions of
the job, or, while a release replaces the worker, those of its old instance
and its new one. Nothing prevents that, and it is harmless: a second matcher
on a grade is refused by the grade's row lock and, once the first has
cleared, by the rule of one round
per calendar minute; the sweep skips rows another run holds; and the
ledger work takes no lock, because the credit ledger answers each event id
once, so a second run's calls for the same order are replays that move no
money.

A release re-images the service first and the jobs and the worker some
minutes later, so for those minutes rounds run on the previous image. A
change the service and the round must agree on has to work across that
window, or the rounds are paused across that release.

The worker cannot fail a release. If its step fails, or takes more than
eight minutes, the release goes on with a warning, and the next release
tries again. The step, "Deploy the Pool rounds worker (opt-in)", says what
went wrong. Usually the earlier revision is still the one that runs the
rounds. One cause is a new revision that cannot run them: it counts as
started only once a run has held some grade's round without an error (or
found the rounds paused or the book stopped; in `dark`, once it has read its
settings), and after four minutes without that the earlier revision keeps
its place. So while a database is down no release renews the worker. Nor does
a release whose revision is so much slower than the running one that each of
those minutes' rounds is already held when it gets to them; if that happens
twice, pause the rounds just before that step of the next release and resume
them right after it. If the
step failed after the deployment, when it read back what is there, the new
revision may be running already; "What to watch" shows whether rounds run. A
release that holds `us-central1` (`TR_DEPLOY_HOLD_REGIONS`) leaves the worker
as it is.

A release reads the database's address and its server certificate authority
from the instance itself (`gcloud sql instances describe exchange-pg`), each
time, so neither is kept in this repository or in its variables. It reads
the certificate authority in force at that moment and no other: rotating
the instance's server certificate authority needs a release right after it,
and until that release the service, the worker and the jobs still trust the
old one and cannot connect. The release identity needs
`cloudsql.instances.get` for the read, which its project-wide `roles/viewer`
includes ([ci-identities](runbooks/ci-identities.md)).

Everything a release with Pool switched on can refuse is checked first, by
`scripts/deploy/pool_preflight.sh`: in the release's `admit-cloud` job,
before the release takes the deploy lock, and at the top of
`scripts/deploy-gcp.sh`. It refuses an unknown value of the variable, `1`
without the list of workspaces, a read of the instance that fails, an
instance with no single private address, and one with no usable certificate
authority. A refusal there says which, changes nothing and leaves nothing
to recover, and every release after it is refused the same way until the
cause is gone or the variable is back at `0`. The same checks run again
where the values are used (the warm step and the Pool jobs step). A refusal
there needs the instance to have changed while the release was running; it
stops the release before that step deploys anything, and the deploy lock is
then recovered as after any failed release
([Production deployment mutex](#deployment-mutex)).

Nothing is inherited from the serving revision. A release path that does not
carry the variable (a break-glass run, or `scripts/deploy-gcp.sh` from a
shell where it is not exported) deploys the service WITHOUT Pool's settings:
Pool closes at the service, while the worker, the jobs and the schedule stay
as they are. Export `TR_POOL_DEPLOY`, and with `1` also
`TR_AUCTION_ALLOWED_WORKSPACES`, in that shell first.

A release prints none of the connection string, the database's address, the
certificate authority or the list of workspaces, and its refusals blank them
out of anything gcloud says. gcloud's HTTP logging would undo that: with it
on, every read of the service, the worker or a job prints the settings it
carries. A release with Pool switched on therefore turns that logging
off for the Pool scripts' own calls (`CLOUDSDK_CORE_LOG_HTTP=false`), and
that is all it covers. So this is a rule: while the service, the worker or
the jobs carry Pool's settings, do not switch gcloud's HTTP logging on (the
`--log-http` flag, `CLOUDSDK_CORE_LOG_HTTP`, or `core/log_http` in a gcloud
configuration) in any workflow, step or shell whose output other people can
read. That includes a release run with the variable back at `0` while the
serving revision still carries the settings: such a release switches nothing
off.

### Operator listing: one unnamed fixed-price offer

Confirm written authorization for the exact grade, model, input floor,
concurrency and payout workspace. The provider must be postpaid and exclude
Pool usage from ordinary invoices. Use the normal release to enable the seller.
Wait for all production checks, including the Pool jobs, and take the immutable
image digest from the successful release. Never use an email as an ID. Verify
the exact user and workspace IDs privately; the user must own the workspace
and hold a current provider admin grant. Do not sign in as the seller.

Run from the reviewed checkout with the authorized gcloud deploy account and
HTTP logging off. Keep the same request UUID for the entire operation.

```bash
request=$(uuidgen)
args=(--digest "$digest" --request-id "$request" --provider "$provider"
      --admin "$admin_id" --workspace "$workspace_id" --model "$model"
      --grade "$grade" --input-usd-per-million "$floor" --capacity "$capacity")
python -m scripts.operate_pool_offer "${args[@]}"
gcloud logging read 'resource.type="cloud_run_job" AND resource.labels.job_name="JOB_FROM_OUTPUT" AND logName:"stdout"' \
  --project quill-cloud-proxy --freshness=15m --format='json(jsonPayload,textPayload)'
# Check every term of the preview. Only then use its confirmation:
python -m scripts.operate_pool_offer "${args[@]}" --apply "$confirmation"
```

Read the second job's receipt the same way. Require `live` and the same offer ID.
If creation is blocked, use `python -m scripts.operate_pool_offer "${args[@]}" --inspect`.
This is read-only and checks the provider/model/grade even when the portal
assigned a different ID. Only an exact live match returns a live receipt.
Never take a conflict or an absent result as authorization to override a hold.
Running the preview again reads the existing offer and recent settled deliveries;
it cannot resume, replace or reprice it. If uncertain, inspect by the same ID
before any retry. Stop on a changed owner, suspended offer, paused book or
regional mismatch. For rollback use the provider portal pause action; never
edit the book or reverse previously granted work. A floor is not a clearing
price. Verify actual trades against the published minute history.

Each invocation creates an unscheduled, no-retry job with inert defaults and
deletes it on success. No release executes it or grants a new role. After a
failure inspect the named execution and remove only that temporary job once
it is terminal. Cloud Audit Logs identify the invoking operator.

### First run (once)

The database starts empty, and its login may only use what it owns. So the
first run lends the login the instance's admin role for the one step that
creates the schema, and takes it back. Do steps 3 to 5 in one sitting: the
role is lent only for the minutes between them.

1. Arm the wiring dark and let one release run (the next merge that
   deploys, or `gh workflow run deploy.yml -R Lore-Hex/quill-router`):

   ```bash
   gh variable set TR_POOL_DEPLOY --repo Lore-Hex/quill-router --body dark
   ```

2. Check that the release left the schedule paused:

   ```bash
   gcloud scheduler jobs describe trusted-router-pool-round-every-minute \
     --project=quill-cloud-proxy --location=us-central1 \
     --format='value(state,schedule)'
   ```

   It prints `PAUSED` and `* * * * *`. Anything else means the creation
   did not finish. If the state is `ENABLED`, pause it with the schedule's
   pause in step 3 of "Going live". Then read the release's "Deploy the Pool jobs
   (opt-in)" step: it says what it left. A schedule left `ENABLED` or
   `PAUSED` at the cadence `0 0 1 1 *` is finished by the next release. In
   any other state a pause is refused and a later release may not be able
   to finish it: "What a release does" above says what to do then.

3. Lend the admin role to the login:

   ```bash
   gcloud sql users assign-roles trusted-router-control-run@quill-cloud-proxy.iam \
     --project=quill-cloud-proxy --instance=exchange-pg \
     --type=CLOUD_IAM_SERVICE_ACCOUNT --database-roles=cloudsqlsuperuser
   ```

   Proof: the login's roles now name `cloudsqlsuperuser`.

   ```bash
   gcloud sql users describe trusted-router-control-run@quill-cloud-proxy.iam \
     --project=quill-cloud-proxy --instance=exchange-pg --format=json
   ```

4. Run the schema job once:

   ```bash
   gcloud run jobs execute trusted-router-pool-schema \
     --project=quill-cloud-proxy --region=us-central1 --wait
   ```

   Proof: one line, `auction_schema.applied`, whose JSON says
   `"schema":"auction"`, `"schema_created":true` and lists the six grades
   under `added_grades`. It also carries the book's identity as `book_id`,
   twelve hexadecimal characters: write it down for step 6. (If new grades are
   later added to `TR_AUCTION_GRADES` before the schema job is rerun, the round
   tick adds each missing configured grade before running its round.)

   ```bash
   gcloud logging read \
     'resource.type="cloud_run_job" AND resource.labels.job_name="trusted-router-pool-schema" AND "auction_schema."' \
     --project=quill-cloud-proxy --freshness=30m --limit=5 --format='value(textPayload)'
   ```

   A failed execution says why: `auction_schema.settings_error` (the job's
   settings do not validate), `auction_schema.init_failed` (the Store or the
   service could not be built), or a traceback from the database driver
   (read the same job's log without the `"auction_schema."` term). This is
   the first login through the database's IAM binding, so a refused login
   shows up here: if it is refused for lack of `cloudsql.instances.login`,
   suspect the condition on that binding (quill-cloud-infra, the
   exchange-postgres module). Whatever the outcome, do step 5 before you
   look into it.

   `schema.sql` describes the finished schema and carries no upgrade
   statements: the job creates the tables and indexes that are missing,
   replaces the functions and triggers, and never alters a table that
   exists. That is right only for a database that has never held the
   schema, so this first production run must be against the empty
   database. A database is never emptied and used again: a new book is a
   new database, with an identity of its own. The identity is one row in
   `auction_book_identity`, written by this first run and never changed
   afterwards. Every ledger event id carries it, which keeps one book's
   events apart from every other book's, and the credit ledger remembers
   event ids for ever. A hold and its return are named by the order id,
   which whoever places the order chooses. So in a book that started again
   under an identity already used, an order id used before would have its
   hold and its return answered from what the credit ledger recorded for
   the earlier book, instead of being applied. (Payments are named by a
   grant id with a random part and would not collide.)

   After this first run, running the job again is NOT how a change to
   `schema.sql` reaches production. It would apply part of the change and
   not the rest: a new table, a new index and a changed function or
   trigger would arrive, and a changed column, constraint or default of a
   table that exists would not, with nothing said. A change to
   `schema.sql` needs its own reviewed step.

5. Take the role back:

   ```bash
   gcloud sql users assign-roles trusted-router-control-run@quill-cloud-proxy.iam \
     --project=quill-cloud-proxy --instance=exchange-pg \
     --type=CLOUD_IAM_SERVICE_ACCOUNT --revoke-existing-roles
   ```

   Proof: the `describe` of step 3 no longer names `cloudsqlsuperuser`.

6. Prove the first run worked. The first four checks are the ones in the
   header of the module that created the database (quill-cloud-infra,
   `modules/gcp/exchange-postgres`); the fifth is the book's identity:

   - The login is no longer a member of `cloudsqlsuperuser`: the proof of
     step 5.
   - The schema job run once more still succeeds: repeat step 4. This time
     the line says `"schema_created":false` and an empty `added_grades`.
   - The schema and its tables are owned by the login. The second success
     is the evidence: without the lent role, a login that did not own a
     table is refused at that table's first `CREATE INDEX IF NOT EXISTS`
     ("must be owner of table"), and one without rights on the schema at
     the first `CREATE TABLE IF NOT EXISTS` ("permission denied for
     schema"). PostgreSQL makes both checks before it looks whether the
     object exists (checked on PostgreSQL 17). No other login exists that
     could have created them.
   - An ordinary round still runs:

     ```bash
     gcloud run jobs execute trusted-router-pool-round \
       --project=quill-cloud-proxy --region=us-central1 --wait \
       --update-env-vars=TR_OPERATIONAL_ANALYTICS_OUTBOX_ENABLED=false
     ```

     It logs one `auction_tick.report` line with a round per grade, the
     `book_id` that the schema job printed and a `fence` whose `outcome` is
     `open` (read it as in step 4, with the job name
     `trusted-router-pool-round` and the text `"auction_tick."`).
     The
     override keeps this one execution from recording the heartbeat, which
     is the point: a recorded heartbeat starts the staleness clock under
     "What to watch", and the schedule is still paused. With the override
     the job has nowhere to write the heartbeat, so after the report it
     logs `auction_tick.heartbeat_failed error_type=RuntimeError` at ERROR
     (the same search shows it), and the execution still succeeds: a
     heartbeat that cannot be written does not change the exit status.

     The execution should end well inside its 150 second limit (the list
     under "What to watch" shows how long it ran): starting up, the wait
     for the end of the minute when it starts in a minute's last 5 seconds,
     the round's 40 second budget and, when pause emails are owed, some 20
     seconds for those all have to fit.
   - The identity row exists, and a second run of the schema job leaves it
     unchanged: the `book_id` on the second run's `auction_schema.applied`
     line (the second check above) is the one the first run printed in
     step 4. A different value, or none, stops you here: do not go live.
     The same twelve characters are the middle of every ledger event id of
     this book (`auction_hold:<identity>:<order>`), for as long as it
     exists.

### Going live

Going live lets orders in. Two things come first:

- The first run is done. Until then the exchange has no tables, and no
  order can be placed.
- The gateway's serving release sends Pool orders. A buyer's order is a
  batch with a `pool` block, sent to the gateway, which registers it on
  this service's routes ("The gateway contract" in the
  [design](design/token-auction.md)). The gateway is released from its own
  repository, so no release here says whether it does. Providers post
  their offers in the provider portal, which needs no gateway.

1. Say who Pool is open to. The list is a repository secret, not a
   variable: this repository's run logs are public and print a step's
   variables.

   ```bash
   gh secret set TR_AUCTION_ALLOWED_WORKSPACES --repo Lore-Hex/quill-router \
     --body '<workspace id>,<workspace id>'
   ```

   Ids are separated by commas, with no spaces. The single character `*`
   opens Pool to every workspace. With `TR_POOL_DEPLOY=1` and no list the
   release refuses to deploy: to the service an absent list means everyone,
   so a list that failed to arrive must not pass for a decision.

   The list decides which workspaces may place an order. It does not touch
   what is already in the book: cancels, order status and the settling of
   granted work do not read it.

   Posting an offer or turning one on needs that list, access to the
   provider's portal, and the provider's slug in a list of its own, the
   secret `TR_AUCTION_SELLING_PROVIDERS` (slugs separated by commas, with no
   spaces; unset means no provider sells). List a provider once we pay it
   after the work is done, with Pool work left off that bill. Removing one
   stops its new offers; an offer that is already on stays on until it is
   paused. To stop all trading at once, see "Stopping".

   ```bash
   gh secret set TR_AUCTION_SELLING_PROVIDERS --repo Lore-Hex/quill-router \
     --body '<provider slug>,<provider slug>'
   ```

   Proof: the next release's warm step logs `Pool deploy: selling on for` and
   the number of listed providers.

   The public pages, `/docs/pool` for buyers and `/docs/pool/providers` for
   providers, are up while the service runs Pool, whoever the list names.

   Proof: the secret is listed with the time it was set (its value is never
   shown):

   ```bash
   gh secret list --repo Lore-Hex/quill-router
   ```

2. Switch the service on and let one release run:

   ```bash
   gh variable set TR_POOL_DEPLOY --repo Lore-Hex/quill-router --body 1
   ```

   Proof: the release's warm step logs which it deployed, on a line that
   carries `Pool deploy: live for` after the log's time of day: the number
   of listed workspaces, or
   every workspace.

3. Check that the rounds run. The release of step 2 starts them, some
   minutes after its warm step:

   ```bash
   gcloud logging read \
     'resource.type="cloud_run_revision" AND resource.labels.service_name="trusted-router-pool-rounds" AND "auction_tick.report"' \
     --project=quill-cloud-proxy --freshness=10m --limit=3 --format='value(timestamp,textPayload)'
   ```

   Proof: one line for each minute, with the time of that minute's first
   seconds, and a `fence` whose `outcome` is `open`. If it is `paused`,
   resume the rounds as under "Stopping". No line: read the same service's
   `"auction_rounds."` lines and the release's "Deploy the Pool rounds
   worker (opt-in)" step.

   Until then an order may be refused with 503 `pool_unavailable`:
   registering an order and claiming work both need a run in the last ten
   minutes ("The fence", below).

   Then pause the schedule, if it is running. It does no harm beside the
   worker: its runs come later in the minute and are refused (`too_soon`),
   or come first and the worker's are. But it is a second thing to stop.

   ```bash
   gcloud scheduler jobs pause trusted-router-pool-round-every-minute \
     --project=quill-cloud-proxy --location=us-central1
   ```

   Proof: the `describe` in step 2 of "First run" prints `PAUSED`, and the
   worker's lines go on.

4. If pause emails are on (`TR_AUCTION_PAUSE_EMAILS`), do the two proofs
   under "The pause email" below after the first test pause of an offer.

5. Before any planned stop of more than a few minutes (a pause of the
   rounds, or `dark`), cancel the test orders that rest first: what
   rests stays held through the stop, and with `dark` set there is no
   cancel (see "Stopping").

   A cancel of an order with none of its granted work outstanding returns
   what is left of the hold before it answers. Otherwise the return follows
   the last of that work: the service applies it when the work settles, and
   a run when it lapses. A run also applies any return the service could
   not. So before either kind of stop, let the rounds run
   until every cancelled order's hold is back.

   Proof: each of those orders has the status `canceled`, and for each of
   them the service, the worker or the round job has logged
   `auction_ledger.applied` with `kind=release` and its `order_id`:

   ```bash
   gcloud logging read \
     '((resource.type="cloud_run_revision" AND resource.labels.service_name=("trusted-router" OR "trusted-router-pool-rounds")) OR (resource.type="cloud_run_job" AND resource.labels.job_name="trusted-router-pool-round")) AND "auction_ledger.applied" AND "kind=release"' \
     --project=quill-cloud-proxy --freshness=1h --limit=50 --format='value(textPayload)'
   ```

### The pause email

Off by default since December 2026: nothing is sent, and none of the lines
below is logged. The pause ends by itself after 15 minutes, the portal shows
it, and operators get the Sentry error.

`TR_AUCTION_PAUSE_EMAILS` turns the emails on, for each process by itself:
the service, the worker and the round job. One of them with the setting on is
enough to send emails and raise the alerts below, so to stop them it must be
off on all three. Turning it on also sends what is owed for pauses of the past
24 hours, including pauses that have already ended. With the setting on:

When too many requests to a provider's offer fail, the exchange pauses the
offer (the rule is under "grants/overload" in the
[design](design/token-auction.md)), and the people with access to that
provider's portal are told by email. An offer the provider turns off in the
portal sends none. Both the service and the rounds can send it, because both
hold the mail credentials:

- the service, right after the report that paused the offer, and again at
  most once a minute while the gateway asks it for work;
- each minute's run, which tries every pause whose email is still owed,
  until the pause is a day old.

Whichever sends it, each person gets the email once. Neither sends while the
book is stopped or unverified ("The fence", below).

A paused offer shows as paused in the provider portal whether or not the
email could be sent. The portal is the record, and the email is only a
notice: a provider who got no email has still been paused, and can see it.

The worker and the round job are given what the control service's own sender
needs, the way the service gets it:

- the mail account's two keys, as Secret Manager bindings:
  `TR_AWS_ACCESS_KEY_ID` from `trustedrouter-aws-access-key-id` and
  `TR_AWS_SECRET_ACCESS_KEY` from `trustedrouter-aws-secret-access-key`,
  each bound only if the secret exists;
- `TR_AWS_REGION` and the `TR_SES_` settings, with the values
  `scripts/deploy/rollout.sh` gives the service.

Both run as the control service's account, which reads those two secrets for
the service today, so nothing new is granted. If either secret is absent,
the release's two Pool steps say which, and no run sends mail until a release
finds both.

Proof, after the first test pause:

- The provider's email arrived.
- Nothing says otherwise: this shows no line at ERROR.

  ```bash
  gcloud logging read \
    '((resource.type="cloud_run_revision" AND resource.labels.service_name=("trusted-router" OR "trusted-router-pool-rounds")) OR (resource.type="cloud_run_job" AND resource.labels.job_name="trusted-router-pool-round")) AND ".announce"' \
    --project=quill-cloud-proxy --freshness=30m --limit=20 --format='value(textPayload)'
  ```

The service logs nothing when it has sent an email, and it is usually
first. `auction_tick.announced` with `pauses=` says how many pauses a run
finished with, which counts a provider with nobody to
write to, so it is not by itself the proof that an email went out. "What to
watch" lists every line.

### Stopping

Before a planned stop of more than a few minutes, know how many orders
rest in the book, because an order that rests keeps its hold until it is
cancelled or a round expires it. Each minute's report says so, for every
grade, in its `resting` part:

```bash
gcloud logging read \
  '((resource.type="cloud_run_revision" AND resource.labels.service_name="trusted-router-pool-rounds") OR (resource.type="cloud_run_job" AND resource.labels.job_name="trusted-router-pool-round")) AND "auction_tick.report"' \
  --project=quill-cloud-proxy --freshness=10m --limit=1 --format='value(textPayload)'
```

- `open_orders`: the orders that rest, waiting for work to be matched or
  for the answer to their hold.
- `open_quantity`: the requests of those orders that nothing has been
  granted for.
- `pending_orders`: how many of them wait for the answer to their hold, so
  that the ledger may or may not have taken it.

It is counted at the end of the run, after that minute's round. It does not
count an order whose work is all granted, and it does not say how much money
is held. `"resting":null` means that the count could not be read that minute,
or that the rounds are paused. Then, and when nothing runs them, the fence
command's `status` ("The fence", below) prints the same counts.

To stop the rounds, whatever runs them:

```bash
gcloud run jobs execute trusted-router-pool-round \
  --project=quill-cloud-proxy --region=us-central1 --wait \
  --args=-m,trusted_router.token_auction.fence_cli,pause
```

Proof: the execution's `auction_fence.status` line says
`"rounds_paused":true`, and the worker's next minute logs an
`auction_tick.report` with no rounds and a `fence` whose `outcome` is
`paused`:

```bash
gcloud logging read \
  '((resource.type="cloud_run_revision" AND resource.labels.service_name="trusted-router-pool-rounds") OR (resource.type="cloud_run_job" AND resource.labels.job_name="trusted-router-pool-round")) AND ("auction_fence.status" OR "auction_fence.rounds_" OR "auction_tick.report")' \
  --project=quill-cloud-proxy --freshness=10m --limit=5 --format='value(timestamp,textPayload)'
```

The command writes a switch into the credit store, which every run reads
before it does anything: the worker's, the schedule's and a run by hand. It
is data, not a setting, so no release undoes it, and neither does a restart of
the worker, a run of the schedule or a restore of the exchange database. It
takes effect as soon as the execution has started and written it, a minute or
two after the command; a run already under way finishes (at most 150
seconds). It works with the exchange database down too: the execution cannot
print the status then, and the proof is its line `auction_fence.rounds_paused`
(or `auction_fence.rounds_resumed`).

To start them again:

```bash
gcloud run jobs execute trusted-router-pool-round \
  --project=quill-cloud-proxy --region=us-central1 --wait \
  --args=-m,trusted_router.token_auction.fence_cli,resume
```

Proof: the execution's `auction_fence.status` line says
`"rounds_paused":false`, and the next minute's report has the outcome
`open`.

If the command itself cannot run, take away what runs the rounds instead:

```bash
gcloud run services delete trusted-router-pool-rounds \
  --project=quill-cloud-proxy --region=us-central1
```

```bash
gcloud scheduler jobs pause trusted-router-pool-round-every-minute \
  --project=quill-cloud-proxy --location=us-central1
```

Proof: the service is gone from `gcloud run services list
--project=quill-cloud-proxy --region=us-central1`, and the `describe` in step
2 of "First run" prints `PAUSED`, beside the cadence the schedule had:
`* * * * *` when running rounds were stopped, `0 0 1 1 *` when an unfinished
creation was paused. (If the schedule was paused already, the second command
is refused, which is what you want.) No release resumes the schedule, but the
next release with `TR_POOL_DEPLOY` at `1` creates the worker again, running:
set the variable to `dark` before it, or have the switch written by then.

While the rounds are stopped nothing does a round's work:

- No matching of resting orders. Open orders and offers stay in the book as
  they are. With the pause switch written, an Instant order is not matched
  either: it is ended at once, unfilled, and its hold goes back while the
  book is still verified. If you stopped the rounds the other way (the
  worker deleted and the schedule paused, the switch not written), Instant
  orders are still matched, each in its own solo round, until the book stops
  being verified ten minutes after the last good run; after that new orders
  answer 503. To stop those too, write the switch as soon as the command can
  run, or close Pool.
- No expiry of resting orders. Apart from Instant orders (above), only a
  round expires an order, so a resting order past its deadline stays open,
  and its hold stays held, until a round after you resume expires it. What
  is left of its hold is released once none of its granted work is
  outstanding: at once if it has none, otherwise when its last grant
  finishes or lapses.
- No lapse of grants that were offered and never claimed, or claimed and
  never finished.
- No drain of the ledger outbox. Every money movement of the exchange is an
  instruction there (`hold`, `charge`, `release`). With Pool open the
  service applies an order's own instructions as it takes the order, ends an
  Instant order, cancels an order or settles its work, so money still moves
  for the first ten minutes of a pause. What waits for a run meanwhile is
  what the service could not apply at that moment (it logs
  `auction_desk.apply_ledger_failed`, or one of the `auction_ledger` lines
  under "What to watch"), and what only a round starts: the return of a
  resting order whose deadline passed, or of one whose last granted work
  lapsed.
- After ten minutes, no new order and no new claim: both answer 503
  `pool_unavailable` until a run has found the book open again ("The fence",
  below). Work already claimed can still be renewed and settled, and orders
  cancelled, but every ledger instruction waits for that run (the service
  logs `auction_desk.ledger_waits`).

A pause loses nothing and applies nothing twice. Instructions are applied
in the order they were written for each order, each under its own event id,
so the first run after `resume` carries on where the last one stopped.

What each off state means for orders that already rest in the book:

- **The rounds paused, whatever the variable says.** Apart from Instant
  orders (which, with the pause switch written, are not matched and are ended
  at once), only a run expires orders and lapses grants. So while there is none, a resting
  order that is not cancelled keeps its hold, past its deadline too: a long
  stop leaves buyers' money held until the rounds run again. The first
  round of each grade after a resume expires every one of its orders that
  is past its deadline, in that one round. What is left of each one's
  hold goes back once none of its granted work is outstanding: at once if
  it has none, otherwise when its last grant finishes or lapses. The
  return is then applied by that run's drain, or by later runs' when the
  queue is longer than one run's 40 second budget.
- **`dark` with the schedule running.** The worker is idle in `dark`. The
  jobs are given the market setting as on, so the schedule, resumed, runs
  the rounds in its place: orders expire at their
  deadlines and their holds go back. This is the state that runs the book
  down. But the gateway's routes are all closed: work granted and not yet
  settled can be neither claimed, renewed nor settled while the setting is
  off. Unless it comes back on before the work's lease ends, the work
  lapses, and what was delivered under it is neither charged to the buyer
  nor paid to the provider.
- **`dark` with the schedule paused** (between the first run and going
  live, and after "stop everything"): nothing new comes in, and nothing
  that rests expires or is returned.

Cancelling a resting order: with Pool open (`1`), whether or not the
rounds run, the service records the cancel and returns what is left of
the hold as step 5 of "Going live" says; a return that waits for granted
work to lapse needs the rounds. With the market setting off (`dark`) there
is no cancel and no status: the order routes answer 503 `pool_unavailable`
without reading the book. So an order that should not rest through `dark`
is cancelled before the variable is set; after that it can only be left to
expire at its deadline, while the rounds run. A key that has since been
deleted can neither look up nor cancel the orders placed with it.

Pausing is the stop for when the rounds themselves are the problem. To close
Pool to new orders and let it run down, set `TR_POOL_DEPLOY` back to `dark`,
release (proof: the release's warm step logs
`Pool deploy: dark (settings passed, Pool closed)`), and resume the schedule,
because that release makes the worker idle:

```bash
gcloud scheduler jobs resume trusted-router-pool-round-every-minute \
  --project=quill-cloud-proxy --location=us-central1
```

Proof: the `describe` in step 2 of "First run" prints `ENABLED` and
`* * * * *`, and within three minutes the round job logs an
`auction_tick.report`. Rounds keep expiring orders at
their deadlines and, as their granted work finishes or lapses, returning
what is left of their holds.

To stop everything, do both: `dark`, a release, the schedule, and once the
book has run down, the pause of the rounds and of the schedule. Setting the
variable to `0` afterwards takes Pool's settings off the service at the next
release. No release removes the worker, the jobs or the schedule, which stay
as they were left (delete them with `gcloud run services delete`,
`gcloud run jobs delete` and `gcloud scheduler jobs delete` if they are to
go). So do not go from `1` to `0` without `dark` in between: that leaves a
worker that runs rounds, on an image that no release renews.

### The fence: a book put back to an earlier moment

The credit ledger is not restored with the exchange database. So after a
restore to an earlier moment (from a backup, or to a point in time) the
ledger is ahead of the book: charges it has already paid would be paid again
for work that clears again, and holds taken in the lost interval stay
debited with no order behind them. The [design](design/token-auction.md)
("A database put back to an earlier moment") says exactly what goes wrong.

The code notices. The book keeps a mark that every run
raises by one, and the credit store keeps a copy under the book's identity.
A run that finds the copy ahead of the book stops the book: no round, no
order, no cancel, no claim, no settlement and no ledger instruction until an
operator clears the stop. Registering an order and claiming work also need a
run in the last ten minutes, so a book put back by more than
that takes neither before a run has looked at it.

Three commands act on it. Each runs in an execution of the round job, whose
account has a login on the exchange, and which does that instead of a round:

```bash
gcloud run jobs execute trusted-router-pool-round \
  --project=quill-cloud-proxy --region=us-central1 --wait \
  --args=-m,trusted_router.token_auction.fence_cli,status
```

`status` changes nothing. `stop` stops the book, and puts the copy in the
credit store ahead of the book's mark, so that whatever moment the book is
then put back to, the next run finds it behind. `clear` lifts a stop. Each
prints the state it leaves, as one line, if it can read the exchange:

```bash
gcloud logging read \
  'resource.type="cloud_run_job" AND resource.labels.job_name="trusted-router-pool-round" AND "auction_fence."' \
  --project=quill-cloud-proxy --freshness=10m --limit=5 --format='value(textPayload)'
```

The line is `auction_fence.status` with `book_id`, `book_mark`,
`ledger_mark` (the copy), `verified_at`, `stopped_at`, `stop_reason`
(`restored` or `operator`), `stop_ledger_mark`, `rounds_paused` (see
"Stopping"), and the `resting` counts. The copy ahead of the book
(`ledger_mark` above `book_mark`) is what makes the next run stop the book.

#### Before a restore

This is a rule, not advice: the fence cannot see history lost since the last
round, and step 3 is what makes it see a restore to any moment.

From the decision to restore on, money goes back for no Pool order. "After a restore"
says for how long.

1. Stop the rounds, with the command under "Stopping", which has its proof.
   Then wait three minutes: a run that had already started could undo part
   of step 3, and none lasts longer.

2. Close the service to orders, and let one release run:

   ```bash
   gh variable set TR_POOL_DEPLOY --repo Lore-Hex/quill-router --body dark
   ```

   Proof: the release's warm step logs
   `Pool deploy: dark (settings passed, Pool closed)`. The service takes
   orders until that release has finished, so the restore waits for it.
   (`0` closes the service as well; `dark` keeps the jobs and the worker on
   the release image.)

3. Stop the book:

   ```bash
   gcloud run jobs execute trusted-router-pool-round \
     --project=quill-cloud-proxy --region=us-central1 --wait \
     --args=-m,trusted_router.token_auction.fence_cli,stop
   ```

   Proof: the `auction_fence.status` line has a `stopped_at`, and its
   `ledger_mark` is above its `book_mark`. An execution that failed may have
   stopped the book without putting the copy ahead; run it again. If the
   exchange database cannot be reached any more, this step cannot be done:
   go on, and do it right after the restore instead.

The stale-heartbeat page under "What to watch" fires while the rounds are
paused; here that is expected. The pause outlives the restore: it is not in
the exchange database.

#### After a restore

No claim for a Pool order is paid or repeated ("Sealed Pool order compensation", above)
from the decision to restore until the book is reconciled and the stop is cleared, which
is step 3 here. Finish an `--apply` that is under way first, or note in the claim's
record that its answer is open. A book that was put back can show an order as open that
has its release already.

1. Stop the book (step 3 above), also if you stopped it before the restore:
   the book that was put back does not know that. The proof is the same. Do
   not skip this because the restore went back only a moment: that is the
   case the code cannot see by itself.

2. Reconcile the book with the credit ledger by hand: every order that was
   not final and every grant that was not settled at the restored moment,
   and every hold of this book's identity (`auction_hold:<identity>:<order>`)
   that has no order behind it any more. There is no tool for this yet. The
   market stays off until it is done: no `resume` of the rounds, not
   `TR_POOL_DEPLOY=1`, and no `clear` before it.

3. Run `status` once more, and clear the stop, naming the `stop_ledger_mark`
   that it prints:

   ```bash
   gcloud run jobs execute trusted-router-pool-round \
     --project=quill-cloud-proxy --region=us-central1 --wait \
     --args=-m,trusted_router.token_auction.fence_cli,clear,--ledger-mark,<stop_ledger_mark>
   ```

   With another number it refuses, which keeps a command written for one
   stop from lifting a later one. It also refuses
   (`auction_fence.clear_refused reason=mark_moved`) if the copy has moved
   past that number since. Two things move it: rounds that another copy of
   this database runs under the same identity, and a `clear` that failed
   half-way (by one). A failed `clear` does not rule out the other copy, so
   look for one in either case, switch it off, and reconcile what it did.
   Then run `stop` again, which records the new number, and clear that one.

   Proof: the `auction_fence.status` line has no `stopped_at`, and its
   `book_mark` is not below its `ledger_mark`. An execution that failed may
   have cleared the stop all the same: the line says which.

4. Resume the rounds as under "Stopping", and switch the market on again as
   in "Going live", steps 2 and 3.

#### If the book stopped and nobody restored it

Do not clear it. `stop_reason` `restored` means that the book has lost
history that it had committed, and a failover of the regional pair does not
do that. Find out what did: a restore, a copy of the database that the
release now points at, a replica that was promoted. Then do the steps of
"After a restore".

A database created anew is not a restored one: it has an identity of its
own, and the fence lets it run. The holds of the book it replaces stay
debited until someone returns them by hand.

### What to watch

- **The heartbeat.** A run that was not a total failure records
  `job:auction-tick`. If it cannot write it, it logs
  `auction_tick.heartbeat_failed` at ERROR and keeps its exit status: the
  missing heartbeat is the signal. A run that found the book stopped, or
  could not verify it, is a total failure: it records none and exits 1. A
  paused run records none either, but is no failure. The remediator
  pages `heartbeat-stale` when the newest one is older than 11 minutes:
  nothing runs the rounds, every run is failing, the credit store is
  down, or the book is stopped. A heartbeat is stamped with the start of its
  five-minute window, so the page comes some 6 to 11 minutes after the last
  good run. That includes rounds paused on purpose, whose runs record none:
  after the first recorded heartbeat, a pause longer than that pages until
  the rounds are resumed. The heartbeat says that a run was made, by the
  worker or by the job; it does not say that every instruction was applied.
- **The fence.** Each minute's report has a `fence` part. `outcome` is
  `open` (the rounds ran), `paused` (see "Stopping"; every run logs
  `auction_fence.paused`), `stopped` (see "The fence" above; every run logs
  `auction_fence.stopped` at ERROR) or `unverified`: the run could not read
  or write the book's mark, so it did nothing else. `auction_fence.unverified`
  at ERROR names the step, and `auction_fence.missing` says that the exchange
  database has no fence (its table or its row), which the schema job creates.
  An `unverified` run that is followed by an `open` one needs nothing.
- **The worker.** It logs `auction_rounds.started` (or `auction_rounds.idle`
  in `dark`) when it starts and `auction_rounds.stopped` when a release
  replaces it. One of each for every release is normal. More starts than
  that are a worker that ended by itself: after `auction_rounds.giving_up`
  (five failed runs in a row), or with a list of stacks that starts with
  `Timeout` (a run that hung). `auction_rounds.run_failed` is one run that
  raised an error; the worker goes on.

  ```bash
  gcloud logging read \
    'resource.type="cloud_run_revision" AND resource.labels.service_name="trusted-router-pool-rounds" AND ("auction_rounds." OR "Timeout")' \
    --project=quill-cloud-proxy --freshness=6h --limit=20 --format='value(timestamp,textPayload)'
  ```

- **Instant orders.** The service, not the worker, runs an Instant order's
  solo round, so these lines are in the service's log.
  `auction_desk.instant_failed` (with `order_id` and `error_type`): the solo
  step raised an error, and the order rests for its 60 seconds like an
  ordinary one. `error_type=ConflictError` is the 3 second lock wait limit: a
  few are normal when many Instant orders arrive for one grade at once.
  `auction_desk.instant_skipped` (with `reason`): `paused` or
  `pause_unreadable` means the order was ended unfilled because rounds are
  paused or the switch could not be read; `stopped`, `unverified` or
  `missing` means the book was not verified and the order was left as it
  was. Nothing pages on these lines yet.

  ```bash
  gcloud logging read \
    'resource.type="cloud_run_revision" AND resource.labels.service_name="trusted-router" AND "auction_desk.instant_"' \
    --project=quill-cloud-proxy --freshness=6h --limit=20 --format='value(timestamp,textPayload)'
  ```

- **Failed executions of the job** (runs by hand, the fence's commands, and
  the schedule's when it is running).

  ```bash
  gcloud run jobs executions list --job=trusted-router-pool-round \
    --project=quill-cloud-proxy --region=us-central1 --limit=10
  ```

- **Each minute's report.** `auction_tick.report` is one JSON line per run
  (`book_id`, fence, rounds, sweep, ledger, resting, `error_count`).
  `error_count` counts the parts that failed: each grade whose round raised
  an error, the sweep, and the drain, which counts when it raised an error
  or left any instruction failed; a run that the fence kept from doing
  anything counts all of them. The line is logged at ERROR when the count is
  above zero. A partly failed run still records its heartbeat, so this line,
  not the heartbeat, is where a failing grade or a failing drain shows.
- **Rounds that were refused.** A round's `refused_reason` is one of four
  words, and none of them raises `error_count`. `too_soon` is normal: the
  grade already cleared in this calendar minute, which is what a second
  run inside one minute gets (a retry, an overlap, a run by hand).
  `halted`: the grade is halted, and the round only expired orders.
  `conflict`: another run held the grade at that moment, or the database's
  clock was not ahead of the grade's last round. `book_refused`: the book
  refused the round for a reason of its own, such as a round total above
  its limit; that one is worth a look when it repeats.
- **Instructions that did not apply.** A single instruction that fails
  raises `error_count` by one, through the drain, so the report is logged
  at ERROR. The heartbeat is still recorded as long as some part of the
  run worked (a grade's round, the sweep or the drain). The failure shows
  as `"failed"` above zero in the report's `ledger`
  part (beside `"applied"` and `"refused"`), with one line naming the
  order: `auction_ledger.failed`, `auction_ledger.hold_unanswered`,
  `auction_ledger.hold_answer_conflict`, `auction_ledger.invariant_failed`
  or `auction_ledger.order_error`. (The service logs the same lines for an
  instruction it tried itself; the next run tries that one again.) A
  failed instruction is one the run
  could not confirm as applied. It usually stays pending, keeps the later
  instructions of its own order waiting (and of no other order), and is
  tried again by the next run. Not always: the answer conflict below is
  not tried again, and an instruction is already applied when its mark was
  written and only the acknowledgment was lost, or when another run
  completed it in the meantime. Trying again moves no money
  twice, because the credit ledger answers each event id once. So a
  `"failed"` that clears by itself was a passing error:
  `auction_ledger.failed` with `reason=store_error`, a hold the ledger had
  not answered yet, or an `auction_ledger.order_error` raised by a lost
  connection to the exchange database. What needs a person is the same
  instruction failing run after run: the lines carry `order_id`, and
  `outbox_id` when an instruction was in hand, so compare them across
  runs. These do not clear by themselves:
  - `auction_ledger.failed` with `reason=missing_credit_account`: the
    workspace on the line has no credit account, so a provider's earnings
    (`charge`) or a buyer's returned hold (`release`) cannot be paid. A
    charge that waits keeps that order's release waiting behind it.
  - `auction_ledger.invariant_failed`: the worker refused an instruction
    because the order's own numbers do not add up. It fails again every run
    until someone looks.
  - `auction_ledger.hold_answer_conflict`: the ledger's answer about a hold
    contradicts the one the exchange already recorded for that order. The
    recorded answer stands and the instruction is not tried again, so the
    line comes once: it needs a person the first time.
  - `auction_ledger.order_error` for the same order run after run: an
    exception nobody foresaw while that order was being applied; the line
    names its type and where it was raised. The drain counts the ones
    raised with no instruction in hand as `order_errors`, which is part of
    `"failed"`. One such line is worth a look, and has an alert (below).
- **Pause emails that were not sent.** Every line about them has the text
  `".announce"`; the command under "The pause email" reads them from the
  worker, the round job and the service. These are at ERROR, and each means
  that a provider may not have been told:
  - from a run: `auction_tick.announce_failed` (the step itself
    failed) and `auction_tick.announce_unsent` (emails are owed and the run
    cannot send them, with `reason=sender_disabled`,
    `reason=credit_store_unavailable` or, when the fence kept the run from
    doing anything, `reason=book_not_open`); neither changes the run's
    outcome or the heartbeat;
  - from either, about a delivery: `auction_overload.announce_failed`,
    `auction_overload.announce_send_failed`,
    `auction_overload.announce_not_sent`,
    `auction_overload.announce_out_of_time`,
    `auction_overload.announce_not_attempted`,
    `auction_overload.announce_interrupted` and
    `auction_overload.announce_no_recipients`;
  - from the service: `auction.announce_failed` and
    `auction.announce_sweep_failed`.

  The pause stands whatever they say, and the provider portal shows it. Each
  minute's run tries again until the pause is a day old, except
  after `auction_overload.announce_no_recipients`, which is final. What is
  unsent then, tell the provider by hand: no line says that the day ended.
  Four lines are not errors: `auction_tick.announced`,
  `auction_overload.announce_stopped` (the offer was turned back on, so
  nothing more is owed), `auction_overload.announce_claim_lost` (another
  process took the delivery over) and `auction.announce_sweep_retry` (the
  server dropped the connection, for example during the database's weekly
  maintenance, and a later sweep retries automatically; if the connection
  dropped while an email was owed, `auction_overload.announce_interrupted` is
  logged as an error too and pages).
- **The oldest unapplied ledger instruction.** Nothing reports its age yet.
  Until something does: `"reached_end":false` minute after minute means the
  drain is not getting through the queue inside its budget.
  `"reached_end":true` means only that the drain read to the end of the
  queue, not that everything in it was applied, so read `"failed"` beside
  it: a count above zero minute after minute is one instruction that keeps
  failing or different ones each time, and the lines' `outbox_id` say
  which.

These page, beside the heartbeat. Each is one file under
`scripts/deploy/gateway-alerts/`:

| File | What it pages on |
|---|---|
| `pool-no-round.yaml` | The worker has completed a round in the last six hours and none in the last five minutes. A run that finds the rounds paused counts as completed, so `pause` does not page here; `dark`, or a worker taken away, does, once. The page closes six hours after the last round whether or not anything recovered: the heartbeat's is the one that stays open. |
| `pool-round-errors.yaml` | A run's `auction_tick.report` at ERROR. |
| `pool-ledger-failed.yaml` | `"failed"` above zero in at least five of the worker's runs in ten minutes. |
| `pool-ledger-order-error.yaml` | Any `auction_ledger.order_error` line of a run: `order_errors` above zero, or the same exception raised with an instruction in hand. |
| `pool-pause-email.yaml` | Any of the ERROR lines above that say a pause email was not sent, from a run or from the service. |
| `pool-fence-stopped.yaml` | A run found the book stopped (`auction_fence.stopped`). |

They page only once the "Configure Gateway Reliability Alerts" workflow has
been run since the files landed or changed. No release starts it; its
`confirmation` input must be `APPLY`, and it then runs
`scripts/deploy/gateway_reliability.sh --apply`. Until then only the heartbeat
pages, and what an earlier run of that workflow set up. While the lines go
on, those that read single lines notify again at most every half hour.

Still owed: a worker that restarts again and again; a failed execution of the
round job; the other ledger lines that need a person; and, once the exchange
reports it, the age of the oldest unapplied ledger instruction.

One line has no alert and cannot have one here. When the gateway ends a Pool
batch with work that it could not settle, it writes
`batch.auction_given_up`, with the batch, the order and the grants. But the
gateway's image does not let the platform forward its output
(`tee.launch_policy.log_redirect` is `never`), so the line does not reach
Cloud Logging.
