# TrustedRouter onboarding

This directory is the source of the independent Cloud Run job
`trusted-router-welcome` (us-central1), not part of the router request path.
Cloud Scheduler calls it every five minutes. A checkout, test run, or push
to this directory does not start a sender. The laptop sender is retired.

## Sequence

All eligible signups since the December 23, 2026 rollout enter the sequence.
The original experiment's holdout stays excluded. The signup cursor and all
prior deliveries carry forward across releases. Do not restart the experiment.

| Message | Earliest time | Conditions |
| --- | --- | --- |
| Welcome | 15 minutes after signup | No successful call or purchase. Expires at 6 hours. |
| Question | 48 hours | Expires at 72 hours. Runs without mailbox access. |
| Privacy | Day 6 | Expires at day 7. |
| Purchase | First purchase in the first 30 days | Within 24 hours of purchase. Takes priority. |

These are eligibility thresholds, not delivery guarantees. The job reads
bounded signup queue ranges and primary-key lookups through read-only
Spanner views. The signup flow supplies marketing consent. Before sending,
it rechecks account eligibility, opt-outs on the shared marketing list and SES
suppression. A paid account is still subject to opt-outs. Templates render
text and HTML with campaign tags and a shared unsubscribe link. Customer
emails come from joseph@welcome.trustedrouter.com; replies go to
replies@trustedrouter.com. Preview reporting is separate. Staff previews
require an explicit internal `WELCOME_PREVIEW_TO`; it is not needed for live
mail or the AWS simulator.

## Local checks

Run from `ops/welcome` with Python 3.12 and uv. Tests use only local fixtures.

```sh
uv sync --frozen
uv run --frozen ruff check .
uv run --frozen mypy --ignore-missing-imports *.py
uv run --frozen python -m pytest -q
terraform -chdir=infra fmt -check
terraform -chdir=infra init -backend=false -lockfile=readonly
terraform -chdir=infra validate
```

## Existing production deployment

The AWS role trusts the dedicated Cloud Run identity. It grants SendEmail
only for the approved address and the welcome identity, configuration set
and shared unsubscribe list. No AWS keys or Gmail credentials are required
in the container. Keep ledger snapshots, subscriber records, credentials,
plans and Terraform state out of Git and build contexts.

1. Build from a reviewed merge commit using this directory as the context.
   Inspect `gcloud meta list-files-for-upload` first. The Docker build runs
   the tests before producing the non-root runtime image. Pin the published
   digest, never a mutable tag.
2. Use the existing dedicated Terraform backend in `infra/versions.tf`,
   not the router root state. Initialize with `terraform -chdir=infra init
   -reconfigure -lockfile=readonly`. The reader role and views already
   exist. `infra/welcome.sql` records the original views and grant; Terraform
   checks its checksum but never executes it. Changes to the views require a
   separately reviewed migration. Stop on missing state, a proposed replacement, a schema replay
   or a second scheduler. Review every saved plan before applying.
3. For sender changes plan with `-var=phase=canary` and `-var=image=...`
   (full registry URL including the digest). Confirm scheduling is paused
   and earlier tasks have finished. Run one hosted canary. It sends only
   to the SES success simulator, without reading signup or delivery data.
   Require simulator acceptance and a closed SES sending window. For a
   non-sending read/write check against the current ledger use `phase=verify`
   while idle; it validates the unchanged contents and never enrolls anyone.
4. Plan and apply `phase=live` with the same digest. Check the actual scheduled
   execution, aggregate log, heartbeat, zero pending sends and closed SES
   window. Authorized operators can run `uv run --frozen python cloud.py report`
   for a read-only aggregate report. Do not use the retired local ledger.

The launch and rollout timestamps, consent flag and rendered template digest
are pinned. A content change requires a separately approved digest migration;
never bypass validation. The handoff tools and stage snapshot were only for
the initial migration, not a deployment step.

## Delivery safety

The private `live.sqlite` object is authoritative. The worker records one
intent per account and step and must win a storage generation check before
contacting SES. A stale worker stops. An accepted message ID is persisted
immediately. An uncertain result stops further sending. Do not blindly retry,
delete a pending record or restore an older snapshot. Pause scheduling, let
in-flight work finish and reconcile the exact version against SES records.
Roll back code only against the current ledger.

Ledger writes are spaced about a second apart and a `429` from Cloud Storage is
retried a few times; a `429` stores nothing, and the generation check still
guards the retry. Any other write failure stops the run as before.

SES throttles its two lookups of a subscriber (the suppression list and the
contact) at about one a second, and at times the calls of a send. The client
makes one attempt for each call, so one that is refused with
`TooManyRequestsException` has done nothing: a lookup, and each call of a send,
is asked again after 1, 2 and 4 seconds. A lookup that stays refused stops the
run before the send. If SES keeps refusing to open the sender or to take the
email, nothing has gone out: the run takes the intent back and stops, and a
later run sends the email if it is still due. Any other failure of a send may
have come after SES accepted it. It is never repeated, and stays pending.

A run starts on no further member after two minutes, and the next one goes on
from there: the task is stopped after 270 seconds, and a send must not be cut off.
New accounts are enrolled after the sends. One that is due at once, such as an
early buyer, gets the email in the next run, five minutes later.

An alert policy, "Welcome worker is failing or stopped", emails the
"TrustedRouter security alerts" channel after three failed runs in 30 minutes,
or 30 minutes without a successful run. One failed run that recovers on the
next tick raises nothing.

### Reconciling a pending send

Done on 2026-12-28, for a send of 2026-12-25 whose second ledger write was
refused with `429`, and on 2026-12-31, for a send that SES itself had refused
(since then the job takes such an intent back by itself):

1. Pause the scheduler and wait for the running execution to end. See that the
   sender is closed: `aws sesv2 get-configuration-set --configuration-set-name
   trustedrouter-welcome --query SendingOptions` has `SendingEnabled` false. If
   not, close it (`aws sesv2 put-configuration-set-sending-options
   --configuration-set-name trustedrouter-welcome --no-sending-enabled`) and look
   again. No run starts while it is open.
2. Read the pending `delivery` row from a copy of `live.sqlite`, and the log line
   of the run that stopped with it.
3. Create an SES message-insights export from the row's `ts` (when that run
   began) to when it ended. The message whose ID is not in the ledger, with the
   matching step's subject, is the pending send: SES accepted it. An export
   without it proves nothing by itself, since SES lists a message late.
4. If it was accepted, set that row to `accepted` with the message ID. Delete the
   row, and it alone, only if the log line shows that SES refused the send itself
   (`TooManyRequestsException`, with `deliver` at the line of `send_email`) and
   the export does not have it either. In every other case leave it, and look
   again an hour later. Upload with `ifGenerationMatch` set to the generation you
   read.
5. Resume the scheduler and check the next run's log line.
