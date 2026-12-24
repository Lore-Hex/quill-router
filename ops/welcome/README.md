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
