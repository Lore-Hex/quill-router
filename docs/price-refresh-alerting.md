# Price refresh alerting

`price-refresh-alerts.yml` observes completed `refresh-prices.yml` runs on main
and checks freshness independently every hour. It runs trusted main code with
Python's standard library, without the refresh job's dependencies, GCP login,
provider keys, or artifacts. Existing price, coverage and exact-SHA CI gates are
unchanged.

## Signals

Featherless discovery checks up to 12 new or previously unavailable routes per
refresh. A provider 429 ends the batch. Unchecked routes stay disabled as
`awaiting-canary`; this is not a provider outage. The next hourly refresh
rotates the batch. Publication requires a priced, entitled route to return
the requested model ID, visible text, and consistent metered token counts.

* **Refresh failed:** installation, authentication, parser, coverage, publication,
  deploy-check, timeout, and active cancellation failures send an error. The
  deploy check is the job's last step (stage `deploy_dispatch`): it fails when
  it cannot tell whether a waiting snapshot needs a rollout, when its dispatch
  of `deploy.yml` fails, and when a snapshot is past the limit but main's head
  already had a deploy run that delivered nothing. Superseded queued
  cancellations are not incidents. The observer scans recent completions too,
  so coalesced completion notifications do not silently hide a recent failure.
* **Catalog stale:** no validated refresh in six hours sends a separate error.
  Only the `Catalog refresh validated` step counts. A successful run that only
  schedules recomputation because main moved does not count. A no-change run
  counts because it validated the current catalog. This measures publication,
  not deployment health, which remains covered by the release checks.
* **One provider's prices stuck:** a refresh that cannot read one provider's
  prices, or that holds a price rise for review, keeps that provider's old
  prices and still succeeds, so none of the signals here see it. Once a day, at
  14:00 UTC, the route-health sweep of the running service names every price
  list with a route on sale that no refresh has renewed for 24 hours
  (`price-lists-stuck`, `report_stuck_price_lists`). The issue "[bot] Provider
  prices held for review" says why a list is held. A list that is named and not
  in that issue has its reason in the refresh's log (one kept by the mass-prune
  guard, for example). A provider that is off sale on purpose has no route, so
  it is not named.
  Many rises of 2x or more end their own wait (`scripts/pricing/price_rises.py`):
  one below 100x needs no approval once the provider's price API
  (`PRICE_FEEDS`) has stated a rise of 2x or more from the published price in
  every refresh for about three hours, at most 100 minutes apart, unless the
  refresh finds a lower price for that provider on OpenRouter. The prices read
  meanwhile may move, as some providers' do every hour or two, as long as the
  highest is less than 2x the lowest; the latest is published. The provider's
  list publishes when nothing
  else in it is held, and the refresh's log and commit message name each such
  rise. A rise that the provider's price page announced needs neither an approval
  nor a wait, whatever OpenRouter shows: the page states the published price up to a day that has come, and
  the new one from then on (`ProviderPricingResult.announced`, which the two
  Google readers fill in). A person still approves the rest in
  `APPROVED_ENDPOINT_PRICE_TRANSITIONS`: another rise read from a web page (also when
  the provider's other prices come from its API), one of a
  price that depends on the prompt's length, a rise or fall of 100x or more,
  and a rise that OpenRouter contradicts. The held-prices issue says which of
  the two each one waits for.
* **A price that is about to end:** `catalog-freshness` warns 48 hours before a
  provider's routes go off sale. It stays quiet for a sale whose end and next
  price the reader has already, with the price change approved
  (`SELF_RENEWING_SALE_ENDS`, which names that one end), as long as a refresh
  has renewed the provider's list in the last 24 hours. It speaks up if the
  routes are still off sale twelve hours after the end.
* **Dropped schedule, self-healed:** GitHub drops scheduled runs (the hourly
  `:37` cron started only twice on 2026-11-18, and the last validated refresh
  that day was 15:52Z until a manual dispatch). When no `refresh-prices.yml`
  run on main was created or started in the last 90 minutes and none is
  in progress or pending (queued, waiting), the workflow observer (`--dispatch-stalled`)
  dispatches `refresh-prices.yml` on main itself, so a dropped cron recovers
  within about an hour instead of paging after six. It never dispatches while
  a run is active: the refresh keeps one pending run per concurrency group, so
  a dispatch then could cancel the queued run. A pending run stops counting
  once a run of main queued after it has started: the group starts runs in
  order, so it will never start. (Run 47900351751 sat queued with no job from
  2026-12-07 and stopped every dispatch.) Age alone does not count: a run can
  wait hours behind one the listing no longer shows. A run in progress on any
  branch counts, since branches share the group. At most one dispatch per 90
  minutes, recorded as `refresh_dispatch` in the durable ledger; a crash
  before the ledger write is still bounded because the dispatched run itself
  counts as a recent start. `--dry-run` prints the decision without
  dispatching. A failed dispatch sends a separate `refresh_dispatch_failed`
  error (same six-hour cooldown) and never stops the failure and freshness
  checks: the stale alert still fires when dispatching does not restore
  publication. The job needs `actions: write` for this. The workflow
  observer runs on GitHub's scheduler too, which is the one dropping the
  refresh cron, so the independent host observer (below) dispatches as well,
  with its own narrowly scoped token. Both apply the same guards to the same
  run list: nothing while a refresh run is in progress (of any branch) or pending and not overtaken,
  and nothing within 90 minutes of a run's creation or start, so the run one
  observer dispatched blocks the other. Their cooldown ledgers are separate
  (the host imports the bot ledger's cooldowns; the bot cannot read the
  host's), so the run list is the shared guard. The only overlap is two
  observers deciding within the same few seconds, both at `:23` when GitHub
  runs the workflow on time: then two dispatches can land, the second waits
  as the refresh concurrency group's one pending run (`cancel-in-progress:
  false`), and it is an extra no-change refresh, not a cancelled one.
* **Watchdog missing:** the observer sends paired Sentry Cron check-ins on start
  and completion, reporting OK only after all reads, delivery and state writes.
  An observer error or ten-minute timeout counts as a failed check-in.
  Sentry monitors this hourly heartbeat
  with a 15-minute grace period (the timer starts within about 40 s of
  :23) and opens the Cron issue after two consecutive failed or missed
  check-ins. A GitHub-wide scheduling outage or a silent host is detected
  outside GitHub about 2 h 15 min after the last check-in, and an observer
  that keeps erroring pages on its second failed run, while one transient
  failure does not page. The host observer reads GitHub directly
  (anonymously, or with its token: see Host observer token) and retries a
  timeout, connection reset, body shorter than its Content-Length,
  truncated chunked body or 5xx twice (2 s, then 8 s). A rate-limit reply (429,
  or 403 with rate-limit headers) with a `Retry-After` of up to 30 s waits the
  longer of that value and the same 2 s, then 8 s backoff; a longer
  `Retry-After`, any other 4xx, a TLS certificate verification failure and any
  other TLS error except a connection that ended mid-TLS fail the run at once.
  A 5xx `Retry-After` is not consulted. Each attempt builds a fresh request, so
  a proxy rewrite of one attempt cannot downgrade the next. The token's
  dispatch POST is attempted once and never retried: a dispatch that timed
  out may already have queued a run, and a second could cancel it. All retries in a run share one 180-second
  window. No read attempt starts unless one slow attempt (two 15-second socket
  timeouts) still fits before 420 s into the run, so a slow run, with or
  without retries, fails with a logged reason and leaves the unit's nine
  minutes room to report. A normal run takes about 20 seconds; a run whose 22
  reads each take 20 seconds now fails at about 400 s where it used to finish
  at 440 s, a deliberate trade for a clean failure. The socket timeout bounds
  each blocking operation, not a whole response, so a server that trickles
  bytes can still hold an attempt longer. systemd's `TimeoutStartSec` stops the
  process; the monitor's ten-minute `max_runtime` does not stop anything, it
  marks the open check-in failed. A failed read logs only a fixed reason, such as
  `(HTTP 403, rate limited)`, `(timeout)` or `(run deadline reached)`, never a
  URL or response body: read it with `gcloud logging read` on the host's
  syslog (`price-refresh-observer.service`). The first successful observer
  run provisions `price-refresh-watchdog`; verify it exists when installing.
  The external observer runs on `tr-clickhouse-3`
  (`scripts/ops/install_price_refresh_observer.sh`); moving or rebuilding that
  host means reinstalling it first. Run the installer from a detached
  worktree at the target SHA, so the installer matches the unit it installs:

  ```bash
  sha=<full SHA merged into origin/main>
  git fetch origin
  git worktree add --detach "/tmp/tr-observer-$sha" "$sha"
  bash "/tmp/tr-observer-$sha/scripts/ops/install_price_refresh_observer.sh" "$sha"
  git worktree remove "/tmp/tr-observer-$sha"
  ```

  The installer refuses to run, before any gcloud call, unless it is
  byte-identical to its own version at that SHA (on 2026-11-19 an older
  installer installed a newer unit without the credential it loads).
* **Host observer outdated:** the host runs a copy, so a fix merged to
  `scripts/price_refresh_alerts.py` does nothing until the observer is
  reinstalled as above. On 2026-12-03 the host still ran the 2026-11-19 copy:
  it had neither the read retries nor the two-failure paging threshold, and
  Sentry still held its one-hour margin and one-failure threshold, so a single
  transient read paged. Each host run now reads main's blob id for the script,
  after the dispatch and the alerts, and compares it with its own bytes. A
  difference is logged on every run that sees it, and its first sighting is
  recorded in the local ledger (`observer_outdated_since`). A copy that still
  differs a day later sends the `observer_outdated` error (six-hour cooldown
  like the others) until a reinstall makes them match, which also clears the
  record. A 404 (the script moved on main) counts as a difference. It is a
  reminder, not a run failure: the check-in stays OK, and a failed check only
  logs a warning, so it can never block the dispatch or the alerts. The read is
  the token's (or an anonymous) public read of one file, and the dry run
  previews the result as `observer_current`. The installer refuses to ship
  bytes other than the committed blob (line-ending settings can rewrite an
  archive), so a reinstall always clears the difference. The unit and timer are
  not compared; the installer always installs all three from one SHA. The
  check only runs once a copy that has it is installed: the reinstall right
  after merging this check had to be done by hand.

The first observed failure sends immediately. Each error class sends at most
once per six hours across runs. Recovery closes the GitHub monitoring issue
but preserves cooldown timestamps, preventing flapping from spending the error
budget. Historical Sentry error issues are not automatically resolved: verify
the cause and recovery before resolving them. Cron recovery is automatic.

## Publication when main keeps moving

The publication step pushes a snapshot to main only after a successful
`ci.yml` run of that exact SHA, whose parent must still be main's head. A
busy main (a merge every 20 to 40 minutes) against a 35 to 55 minute CI run
makes that a race, and the stale alert above is what reports losing it. Two
rules keep the race winnable without ever pushing an untested tree:

* **Carry instead of recompute.** When main moved but changed no refresh
  input (`scripts/pricing/refresh_inputs.py`: the refresh's import closure,
  catalog data, parsers, lock, workflow, and only the `static/` directories the
  social cards are drawn from and written to), the snapshot commit is
  replayed onto the new head and that new SHA gets its own CI run. A change
  to an input still queues a fresh recomputation. Code that reaches a snapshot
  only through its model-change record (the control plane's settings, request
  routing and what they import: `refresh_inputs --checked`) is re-checked
  instead: the carried commit must pass `update_model_changes.py --check` with
  the new main's code. Until 2026-12-09 that code, and all the stores behind
  the route probes, counted as inputs. Until 2026-11-20 all of
  `static/` counted, so every site-page or CSS merge forced a recompute.
* **Start from main's head.** A run created while another one was going is
  checked out at the commit main had then, so it used to recompute a snapshot
  that was out of date before it began. The job now moves to main's head first.
* **Restart at once.** The CI poll checks main about once a minute. When main
  moves, the running CI run can no longer be published: it is cancelled by id
  and the next round starts right away (carry and re-dispatch, or recompute).
  Before, the job waited for the doomed run to finish and then needed main to
  stay still for one more whole CI run. On 2026-11-19 (about 9 hours) and
  11-20 (runs 44782888255 and 44800370604) every round lost. Publication now
  needs one quiet CI-length window after any merge.
* **Keep the CI short on a fresh main.** A data-only snapshot CI run takes
  13-16 minutes. Snapshots carried onto a main commit merged minutes earlier
  ran 45-60 minutes, because data-only skips need the base's own CI run to
  have succeeded. Without that success, ci.yml compared the snapshot with an
  older green commit and ran the path-scoped matrix: run 44823279053 lost six
  rounds this way on 11-20. Now, when a `scope=paths` dispatch sits on a base
  whose push run is still running, ci.yml takes the data-only skips, and a
  `base-ci` job waits for that push run to succeed. The run concludes success
  only if the push run does. The quiet window a refresh needs shrinks from
  about an hour to about the base's own CI time.

* **Accept a data-only snapshot onto the newer main.** Even a 17-minute
  snapshot CI run loses to merges about 20 minutes apart: on 2026-11-25 run
  45553277992 restarted CI four times and published nothing from 03:32Z to
  past 07:00Z. Now a merge during the snapshot's CI run no longer cancels it
  when the snapshot changes only data (no self-healed parser). The run
  finishes, and the snapshot commit is carried onto main's head and pushed at
  once. Its statuses name the run that checked its data. That happens only
  when the run concluded success, main gained no refresh input (nor a test of
  today's catalog), and the newest push or dispatch run of ci.yml on main's
  head, if it has concluded, was a success. After the push, the carried SHA gets its
  own exact-SHA ci.yml run. deploy.yml's `gate-on-ci` deploys nothing without
  a green run of that exact SHA. The job's "Wait for the accepted snapshot's
  own CI run" step (`scripts/pricing/accepted_snapshot_ci.py`) waits for it.
  It reruns failed jobs once (only while the request and the same 10-minute
  search for the rerun fit before its own deadline), and otherwise fails the
  refresh with the `git revert` to make. Main's branch protection is not
  strict, so a pull request gets the weaker form of this guarantee: tested on
  an earlier main, merged onto a newer one. A snapshot that changes a parser,
  or whose acceptance is refused, keeps the exact-SHA path above.

CI run 49989033960 hit the proof job's 45-minute limit. GitHub reported a
cancellation, not a failure. Each proof shard now runs under a 40-minute
process deadline (30 seconds to stop after TERM) inside that job limit.
On a responsive runner this gives a stalled test process time to fail the
step and the normal failed-job retry a chance to run. A cancelled run, such
as one that lost a runner, never counts as a pass. The publication step reruns
its cut-off jobs once, as it does failed ones: those of the snapshot's own run,
and those of main's push run on the parent that the snapshot's `base-ci` job
waits for. The parent is rerun only if that was its first attempt, main has not
moved since, and `base-ci` (with the `CI` summary) is all that failed in the
snapshot's run: another failed job there may be the snapshot's own fault. On
2026-12-30 the parent's rerun was still refused after a cancellation, and a
good snapshot was withheld.

Rounds are bounded: at most six exact-SHA CI dispatches. Their time limits
count from the job's first step, which records `REFRESH_STARTED_UPTIME` before
the checkout, so setup, the refresh and the quarantine re-check are all
charged. Every limit, deadline and poll budget in the job is measured on one
clock: the machine's uptime (`/proc/uptime`, CLOCK_BOOTTIME), as seconds
elapsed since that start. A wall clock (`date`, bash's `$SECONDS`) can step
back or forward with a time correction; uptime never does, so no step can
move a limit. The wall clock is read only for real timestamps (commit
messages, GitHub API times). A runner whose uptime cannot be read fails the
first step; one that cannot read it later counts every limit as reached and
stops waiting, cancelling what it waited for. A computed elapsed time is never
below zero. No new round starts after minute 156, and no snapshot CI run is
dispatched from minute 210: the check comes just before the dispatch, after
the branch push. A wait for a snapshot's CI run stops at minute 210 once the
run is found, and the step then cancels it. A run dispatched just before
minute 210 is looked for until 10 minutes after its dispatch returned, so it
can still be found and cancelled. No reproduction starts from minute 210,
or once the round's poll budget is spent. A rerun is requested only if the
request and the 10-minute search for its attempt (below) both end by minute
210 and within the poll budget. Each round starts with 480 polls (120 minutes
of sleeps). Up to 240 polls reporting `queued` on the selected exact-SHA
first attempt do not count against that budget. This allows for runner
backlogs without extending the job-wide deadline. Missing listings, failed
reads and reruns earn no allowance. GitHub refuses to cancel a run whose latest
attempt has completed, so a wait cut off while the failed attempt is still
the latest could not stop a rerun that starts after it. Without that time,
the failure goes to the quarantine step as it is.

Every GitHub call is bounded. A push (branch, main, the branch's deletion),
a dispatch (the snapshot's, the accepted snapshot's, a recompute) or the
rerun request gets 130 seconds (`timeout -k 10 120`); every other call (the
status calls, a run listing, view or cancel, a fetch) gets 30 seconds
(`timeout -k 5 25`). A poll that fails or times out is asked again at the
next one, so the deadline checks go on and the run is still cancelled at the
end. A dispatch that fails or times out may still have started its run, so
its run is looked for all the same: waited for or cancelled like any other
if it shows up, given up on 10 minutes after the call returned if not. The
same holds for every rerun request of a snapshot's run, however it ends: one
that fails or times out may still have reached GitHub, and one that succeeded
can still list its attempt late. (The parent's rerun on main is looked for only
four times, 15 seconds apart; if it does not show, the snapshot is withheld.)
The rerun is looked for until 10 minutes after the
request returned, and if none appears the step fails, cancelling the run
once more in case the rerun starts late. That search is checked before any
read, so polls that fail cannot keep it going. It is timed on the uptime
clock, which counts every poll's 15 seconds of sleep in full, so it ends by
the 40th poll after the request: inside the poll budget the request
reserved. The minute-210 limit waits for it, since a request that returns a
little past its bound can end it seconds after the limit, and a cut-off
there would cancel the failed attempt. `accepted_snapshot_ci.py` waits for
it at its own deadline too. It gets the job's start as an uptime and its
deadline as minutes since then, reads the time left once against the same
clock, and from there measures every limit on the monotonic clock. A main
push cut off by its timeout may have landed; the fetch
after it tells (the snapshot is then in main's history, even if another
merge followed it), and one that did not land stops the step.

No publication attempt (the exact push, or an acceptance try) starts from
minute 292; a fresh recomputation is queued instead. With every call taking
its whole bound, the CI wait ends by minute 231, and a passed snapshot's
publication by minute 333: an attempt takes at most 34 minutes, and at most
a fetch and three bounded calls follow the last one. That leaves the
accepted snapshot's own CI wait at least its 10-minute search for the run
before it stops by minute 345, cancelling its run within two of its
2-minute calls, so everything fits the job's 360-minute timeout
(`test_the_publication_time_limits_fit_the_job_timeout` does the
arithmetic from the enforced bounds). A run that runs out of rounds queues a
fresh recomputation and ends green without validating, which the stale
alert counts as no publication.

## Provider quarantine

Two December 8 snapshot failures illustrate the distinction between a route
hold and a provider quarantine. Featherless returned 404 twice for Step 3.5
Flash; its resulting delisting is independent of SiliconFlow's retirement of
the same model. Tinfoil listed a positive request fee on Voxtral Small 24B in
addition to token rates. The transcription implementation only settles tokens:
the adapter must hold that route, not publish just the token component. The
last accepted transcription tariff can stay on disk but must not be routable.
Other models can refresh. A fresh, valid token-only contract lifts the
adapter's tariff hold, but does not clear an explicit operator hold.

Historical lifecycle and billing tests use a known serving route. Snapshot
tests separately check the real manifest: a held tariff must have no serving
endpoint. Do not restore a delisted route, widen a price threshold, or skip
snapshot CI to get a refresh through.

From 11-14 to 11-20, nearly every failed refresh had the same cause. One
provider's fresh data broke a catalog contract test in the snapshot's
exact-SHA CI, and that single failure held back every provider's prices. The
cases:

* GMI listing Gemini Carbon (`test_gemini_carbon`).
* Tinker's Inkling hold (`test_thinkingmachines_pricing`).
* Cloudflare, Regolo, Databricks and SambaNova manifests.

When the failure is attributable, the workflow now isolates that provider
instead of failing everything:

1. **Reproduce before rerunning.** When the exact-SHA run fails for the first
   time, the publication step reruns the failed tests that the CI log names,
   offline (`quarantine.py reproduce`). It runs them twice. The first run is
   on that exact snapshot. The second is on the published data the snapshot
   replaced, as a control. Two results together make the failure the fresh
   data's: pytest reports one of the tests failed again on the snapshot, and
   every one of them passes on the published data. A rerun then cannot pass,
   so the step skips the rerun of the failed jobs and goes straight to the
   diagnosis. On 2026-12-05 that rerun cost 15 minutes.

   Any other result reruns the failed jobs once, as before:
   * The tests pass on the snapshot (a flake).
   * They also fail on the published data, as a test does when it needs
     something the offline environment lacks.
   * The reproduction cannot give a clean answer: the log is unreadable, a run
     times out, a collection error, or a tree other than the tested SHA.

   Both runs share a 15-minute budget, and the step takes that time out of its
   120-minute CI polling budget, not the queue allowance.

   Outcomes come from each run's junit report, never from what the tests
   print: a test passed only if its testcase in the report has no skipped,
   failure or error element, and a test the report does not name is not a
   pass. The report is read in its own encoding (UTF-8 or UTF-16, with or
   without a byte-order mark), and a report with any DTD is refused, so no
   entity can stand in for an outcome. A run that times out has its whole
   process group killed. The step bounds the call with `timeout -k 30 1200`;
   the SIGTERM unwinds the reproduction, so the control's published files go
   and its probe is killed. The same holds for every quarantine command that
   runs probes (the diagnosis and the lift re-check too): a SIGTERM kills the
   running probe's process group before the command exits, whenever it comes
   (while the probe starts, runs or is being killed: it is held until the
   kill is done, then delivered). A probe that finishes on its own has
   anything it left running killed too. Each probe runs under a small leader
   process that lives until the group is killed, so the kill can never reach
   a group that reused the id; if the command itself is killed outright, the
   leader kills the group. A SIGTERM while the published files are put back
   waits for git, so they are still put back. After any exit, SIGKILL
   included, the step resets the tree to the tested SHA, removes any file
   only the published tree has (a control cut off inside `git read-tree` can
   leave one untracked), and checks HEAD and the tracked files, every git
   command checked for failure. If the tree cannot be put back, the job stops
   with a "Snapshot tree not restored" error and publishes nothing.
2. **Diagnose.** "Quarantine providers that failed snapshot CI" runs only when
   the exact-SHA run failed: after its one rerun, or at once when step 1
   reproduced the failure. It works as follows:
   * Resets the tree to the snapshot commit CI ran.
   * Downloads that run's per-shard failure records (`test-failures-*`).
   * Reproduces the failed tests locally (`scripts/pricing/quarantine.py`).
     The probes run offline: the provider credentials are stripped from their
     environment and storage is in memory. Every probe runs here, including
     the one step 1 already ran. Suppose a flake failed CI and step 1 and then
     passes: with step 1's result reused, the search would name the first
     provider. Measured here, the flake quarantines nothing.
   * Searches for the fewest changed providers whose committed state, restored
     the same way a failed fetch restores it, makes those tests pass. A
     restored provider keeps the published routes the run whose snapshot
     failed would have kept holding it, through the same code. That run
     records whether it held a price spike (`TR_PRICE_SPIKE_HOLDS`); only
     then did its holds drop the published routes a committed manifest marks
     `routable: false`, and only then do the probes drop them. The run's own
     holds, its spike holds among them, stay as the snapshot has them. Without
     that record the diagnosis quarantines nothing.
3. **Quarantine only on a clean attribution.** Three conditions must all hold:
   * The tests fail on the snapshot as published.
   * They pass with every changed provider restored.
   * They pass with only the chosen providers (at most three) restored.

   Each probe is read from its junit report. The tests fail only as step 1
   reads a failure: pytest reports one of them failed. They pass only if
   every one of them ran and passed; an exit 0 is not enough. Any probe that
   is neither ends the diagnosis, wherever in the search it comes, with
   nothing quarantined: a skip, a test the report does not name (or a missing
   or refused report), a timeout or an error. Read as a failure, such a probe
   would steer the search past the provider it restored; read as a pass, onto
   it. Either way a healthy provider could be named.

   Each of these cases quarantines nothing, and the failure stands as before:
   * The failure does not reproduce (a flaky test).
   * A probe neither fails nor passes, as above.
   * No provider explains it, as with the 11-20 Hy3 fixture bug.
   * The failure is a collection error.
   * More than three providers would be needed.
   * The 40-probe budget runs out.
4. **Hold.** The quarantined providers are saved in the run's
   `price-quarantine` artifact. "Load provider quarantine" in every later run
   reads the newest one and sets `TR_PRICE_QUARANTINE`. While the quarantine
   lasts, `refresh.py` treats a quarantined provider exactly like a failed
   fetch:
   * It keeps the committed manifest, parser and snapshot endpoints.
   * It lists the provider under "Held for price review", which opens the
     held-price issue.
   * The provider counts toward the majority-failure rule.

   The run that quarantined dispatches a recompute. That new snapshot goes
   through the whole exact-SHA CI gate. Nothing unverified is published, and
   the held provider keeps its last published prices.
5. **Lift early.** Each entry records the failed tests. Every refresh lets
   the fresh data of up to three such providers in on probation. Once the
   snapshot is written and any spike holds have settled, it runs those tests
   on it offline, within 15 minutes for all of them.

   The entry is lifted only if every one of the tests ran and passed. A skip
   (a test that needs a database the runner lacks) does not count. A lifted
   provider's fresh data goes through the snapshot's exact-SHA CI like any
   other provider's, and a failure there quarantines it again.

   An entry records every test its diagnosis saw fail, so providers
   quarantined by the same failure share a list. With more than one provider
   on probation, each one's tests therefore run with the other probation
   providers put back at their committed state: a provider still broken
   cannot keep a repaired one held. They are put back exactly as the hold
   that ends their re-check would keep them, through the same code: their
   published routes already disabled at runtime are kept unless the run
   holds a price spike. The lifted providers' tests then run once
   more, all together, on the snapshot as it will be written (unless it is
   exactly the snapshot each of them passed on); if they do not all pass, or
   no time is left, none of them is lifted.

   Each of these trees is written with the hold's own repair already made:
   a model whose held routes did not come out exactly as published keeps
   its committed row before any test runs on it, so the lift is recorded for
   the snapshot as it is published.

   A lifted provider whose fresh data then spikes (the snapshot changes as
   other probation providers are put back) is lifted no longer: it is held
   exactly as in step 4, its lift is not recorded and the summary does not
   list it as refreshed.

   Otherwise the provider is held exactly as in step 4, with the same summary
   and the same count toward the majority rule, and the entry stays. That
   covers tests that fail, skip, time out or cannot run, and a provider with
   no fresh data left: one a spike holds, or one whose manifest is rejected.

   A lift is recorded in `TR_PRICE_QUARANTINE_LIFTED` only once nothing is
   left to change the snapshot: the spike holds and the other probation
   providers have settled, and the lifted providers' tests have passed
   together. Only then are its fresh data and its manifest notes kept. The
   record is written to a temporary file that then replaces it, so a write
   that fails at any point leaves the record as it was. A lift that cannot be
   recorded keeps the provider held exactly as in step 4, since every later
   step still treats it as quarantined; with no record named at all, nothing
   goes on probation. If `refresh.py` fails after the record is written, it
   removes the record. The state saved for the next run drops the entry only when this
   run's snapshot was published, or there was nothing to publish. If the run
   fails later, the next refresh checks the entry again.

   So a fix in code, or in the provider's data, ends the quarantine at the
   next refresh instead of up to 12 hours later.
6. **Expire.** A quarantine lasts 12 hours. After that the provider is
   refreshed again. If its data still fails, the next failed run quarantines
   it again.

Alerting stays loud:
* The run that quarantines still fails, so the refresh-failed alert fires
  once per new quarantine.
* Each quarantined provider gets a `Provider quarantined from price refresh`
  error annotation.
* The held-price issue names it ("refresh failed: quarantined: ...") until a
  person closes the issue.
* The stale alert still measures publication.

A quarantine lifts by itself within 12 hours of being set, or at the first
published refresh whose fresh data passes the recorded tests. An entry saved
before the tests were recorded (2026-12-05) waits out its 12 hours. To lift one sooner,
for example after fixing the data or the test, delete the `price-quarantine`
artifacts of the last day's `refresh-prices.yml` runs. A run loads the newest
artifact it finds from the last 24 hours, so deleting only the newest one is
not enough.

## Host observer token

The host observer on `tr-clickhouse-3` reads GitHub's REST API directly
(`TR_PRICE_REFRESH_PUBLIC_API=1`: urllib, no gh CLI, local state required,
never writes the issue ledger). Without a token it reads anonymously, which
GitHub limits to 60 requests an hour per address, and refuses
`--dispatch-stalled`. That is still the behavior when no
`--github-token-file` is given.

With `--github-token-file`, every read is authenticated (5,000 an hour) and
the token's one permitted write is `POST
actions/workflows/refresh-prices.yml/dispatches` with `{"ref": "main"}`; any
other write is refused before a request is made. The token is read from the
file, stripped and checked to be one fine-grained token (`github_pat_...`);
it is held in memory only, sent only to `api.github.com` with redirects
disabled, and never placed in argv, the environment, logs, exception text or
Sentry payloads.

* **Token:** a fine-grained personal access token, resource owner Lore-Hex,
  repository `quill-router` only, permission Actions: read and write
  (metadata read is implied). Nothing else.
* **Storage:** Secret Manager `trustedrouter-price-refresh-dispatch-token`
  in `quill-cloud-proxy`, version 1 added 2026-11-19 21:54Z. Terraform
  manages only the secret container (`infra/price_refresh_observer.tf`,
  adopted by an import in `infra/imports.tf`); versions are added by hand,
  so no token is in Terraform state. There is no IAM binding for it.
* **Delivery:** `scripts/ops/install_price_refresh_observer.sh` reads the
  latest version with the operator's own gcloud identity (the owner login or
  `tr-deploy`, which already read every secret and are allowed readers in
  `infra/secret_reader_alert.tf`), exactly as it reads
  `trustedrouter-sentry-dsn`, copies it over IAP and installs it as
  `/etc/tr-price-refresh/github-dispatch.token` (root, 0600). The unit loads
  it with `LoadCredential=github-token:...` and passes `--github-token-file
  %d/github-token --dispatch-stalled`. The host has no Google identity for
  it. If the secret cannot be read, or is not one fine-grained token, the
  installer stops before copying anything to the host.
* **Renewal:** the token expires about one year after creation, around
  **2027-11-19** (check the exact date on the token's GitHub settings page).
  Before then, create a replacement with the same scope, add it as a new
  version (`gcloud secrets versions add
  trustedrouter-price-refresh-dispatch-token --data-file=FILE
  --project=quill-cloud-proxy`, then delete FILE), rerun the installer with
  the current main SHA, and disable the old version and revoke the old
  token. An expired token makes every read fail with 401: the observer
  errors, the `price-refresh-watchdog` Cron issue opens, and refreshes are
  no longer dispatched from the host.

After installing, check on the host (no token is printed):

```sh
systemctl show price-refresh-observer.service -p Result -p ExecMainStatus
journalctl -u price-refresh-observer.service -n 20 --no-pager
sudo stat -c '%a %U %n' /etc/tr-price-refresh/github-dispatch.token  # 600 root
cat /opt/tr-price-refresh/SOURCE_SHA
```

The journal shows `Price refresh monitoring: ...; durable local ledger`, and
`Dispatched refresh-prices.yml on main` on a run that kicked a stalled
refresh (that run then appears as a `workflow_dispatch` run of
`refresh-prices.yml` started by the token's owner). The Sentry
`price-refresh-watchdog` monitor keeps reporting OK hourly.

## Configuration and verification

Set the repository Actions secret `PRICE_REFRESH_SENTRY_DSN` to the existing
Sentry project's ingestion DSN. It is an ingestion credential only, not a
Sentry management token or any production provider key. No IAM grants are
needed. Keep it synchronized if the production DSN rotates.

Run the workflow manually after merging. Confirm:

1. The observer run succeeds, including Sentry acceptance and durable ledger.
2. `[bot] Price refresh monitoring` exists, created by `github-actions[bot]`.
3. The error events appear in Sentry and the `price-refresh-watchdog` Cron
   monitor is present with notification routing to the operator.
4. A second run does not emit duplicate errors inside the cooldown.

For a read-only preview, run `python3 scripts/price_refresh_alerts.py --dry-run`
with `GH_TOKEN` and `GITHUB_REPOSITORY=Lore-Hex/quill-router`. No Sentry or GitHub
writes occur. On initial installation, old successful runs have no publication
marker; freshness is conservatively unknown until a marked refresh completes.

The durable cooldown ledger is stored in the bot-owned issue, including when
closed. Do not delete it or manually edit its hidden state. Malformed state,
API errors, a missing DSN, and Sentry delivery failures fail the observer, not
catalog publication. A failed delivery never advances that event's cooldown.
Check-ins detect observer silence after initial provisioning. Neither this
code nor a successful HTTP ingestion response can restore exhausted Sentry
quota or prove email delivery; verify the project quota and alert routing too.

Only bounded run ID, attempt, commit, run URL, a fixed stage classification,
step number and timestamps leave GitHub. No logs, provider responses, prompts,
outputs, customer identifiers or credentials are sent to Sentry.
