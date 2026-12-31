# TrustedRouter static cloud infrastructure

This Terraform root owns static, rarely changing cloud plumbing whose drift
would otherwise be silent. Changes to these resources should be reviewed as
pull requests. Release and deployment procedures remain owned by the scripts
under `scripts/deploy/`; Terraform must not absorb those procedures.

## Scope boundary

Terraform manages only the resources declared in this directory: the GitHub
AWS deploy role and policies, the ECS execution role's exact-ARN ClickHouse
reader secret grant (`aws_ecs_control_reader.tf`), the AWS EU synthetic-monitoring rule/target,
DLQ/policies/alarms/topic, the existing GCP GitHub workload identity pool
provider with its allowlist and workflow tiers (`gcp_wif.tf`), the three CI
service accounts with what they may read and every tier's impersonation
binding (`ci_identities.tf`, see "Workflow identities" below), and the control load
balancer's Certificate Manager
certificates with their DNS authorizations and `_acme-challenge` records
(`control_lb_certificates.tf`), plus the deploy account's Certificate Manager
role that lets this root manage them, and the Cloud Armor security policies of
the global HTTPS load balancer and the Lightning funding site
(`cloud_armor.tf`), and the GCP gateway fleet's load balancer
(`gateway_lb.tf`: an address, a TCP listener and proxy, a backend service over
the four gateway groups, its health check and the firewall rule for the
gateways' liveness port). That balancer is live: since 2026-12-06 the setting
of quill-cloud-proxy's DNS reconciler is `only`, so the canonical API name and
the names derived from it (its mirror, the plain NYTE name and the backup
domains' copies) resolve to the balancer alone. The per-region names and the
policy names (the confidential and trusted names) keep the attested
instances' own addresses in every setting. The setting is the reconciler's,
not this root's: `off` puts the instance addresses back within about three
minutes while two or more instances attest, and below that floor needs a
hand publish (`docs/runbooks/gateway-balancer.md` in
Lore-Hex/quill-cloud-proxy, "The way back"); see
`docs/design/gateway-load-balancer.md`. Terraform creates the backend service
with the four groups and then ignores its backend set: which groups are
backends, and each one's capacity, are the gateway rollout's and the
operator's (the note's step 3). `gateway_balancer_alerts.tf` watches what the
gateway's DNS reconciler says about the balancer, `dns_reconciler_alerts.tf`
notifies when a reconciler pass stops on a `[FAIL]` guard or none finishes for
ten minutes (its stall policy needs the check under "After an apply"), and
`gateway_uptime_checks.tf` checks `/health` on the API names every minute from
four Cloud Monitoring locations (its first apply needs the uptime-check
permissions in `scripts/deploy/gateway_reliability_iam.sh`).
`gateway_attestation_quotas.tf` asks Google for more Confidential Computing
attestation quota (CreateChallenge and VerifyConfidentialSpace) in each
gateway region. It is on since 2026-12, after an owner's three steps; see "Gateway attestation quotas" below. Google decides
how much of each request to approve.
`tls_custody.tf` is one firewall rule: everything inbound is denied to the tag
that the VM of a gateway release's custody check carries. That check reads the
rule and makes none, so a release changes no firewall rule.

This root also owns the SES sending subdomains `notices.trustedrouter.com`
(`ses_notices.tf`) and `auth.trustedrouter.com` and `account.trustedrouter.com`
(`ses_auth.tf`): their identities, configuration sets with feedback and
reputation destinations, and DKIM, MAIL FROM and DMARC records. The send-only
IAM user's permission to send from them is operator-managed (see
`docs/runbooks/ses-notices.md`).

`java_sdk_maven.tf` is the DNS record of `maven.trustedrouter.com`, the Java
SDK's Maven repository, which GitHub Pages serves from
Lore-Hex/trusted-router-java.

The Token Exchange certificate domains are listed in
`token_exchange_certificate_domains.json`; see "Control load balancer
certificates" below.

The following remain outside Terraform:

- The EventBridge connection `tr-eu-synthetic`. Its API-key value must never
  enter Terraform state; `scripts/deploy/aws_eu_control_plane.sh` owns its
  re-authentication.
- App Runner, ECR, DSQL, and the enclave NLBs. They are deploy-owned or
  data-plane resources.
- The GCP gateway groups themselves, their instance templates and their named
  port `tls:443`. quill-cloud-proxy's deploy tooling owns the groups;
  `gateway_lb.tf` only looks them up.
- The gateway load balancer's backends after their creation: membership and
  capacity. A gateway rollout drains a region by its backend's capacity, so
  an apply must not put it back. A `check` block in `gateway_lb.tf` warns
  while the live backends are not the groups of its map.
- The dead IAM user and access keys formerly used by the deleted `TR_AWS_*`
  secrets. Key-based CI authentication is retired and must not be recreated.

The GCS state bucket `tr-infra-tfstate-quill-cloud-proxy` is also pre-existing
bootstrap infrastructure. This root uses it but does not manage it.

## Every apply re-asserts the whole root

`.github/workflows/infra-apply.yml` plans and applies this entire root on any
merge that touches `infra/**` or `sites/token-exchange/markets.json`. Before
applying the saved plan, `scripts/deploy/check_terraform_plan.py` rejects any
resource deletion or replacement, including unrelated state drift. An intentional
deletion requires a separately reviewed operator plan and apply; automated
deployment has no override for this guard. A run applies the commit it was
started for, so `scripts/deploy/check_apply_is_of_main.py` also refuses, after
each plan is made, a run that is not then of main's newest change of `infra/**`
or `markets.json`: a run of a commit from before that change, one that waited
or that somebody started again, does not apply its plan. It is refused once a
commit of main after its own has changed those paths, and it stays refused
where a later commit puts them back as it has them. A commit that changes
neither path refuses no run, so a run of an earlier commit that only such
commits came after is let through. It is the first check of a plan, before
the one against deletions and those of a restricted release (`[...-only]` in
the title of the pushed commit).

A run that this check refuses starts no other run, and neither does one that
could not read main: each ends as failed, and says what a person does. What
main has at these paths is applied by main's own run, the run of this workflow
that the push of main's newest commit that changed them started. (A change
comes to main as one commit, by one push, whose run is of that commit.) The
run that is refused names that commit, from main's commits as it fetched them:
nobody names it from a clone of their own. Its run, with how it ended, is

    gh run list --repo github.com/Lore-Hex/quill-router --workflow infra-apply.yml --event push --commit COMMIT

Every command of `gh` here names GitHub's host, so none goes to another that a
shell has set; `gh` is signed in to github.com for them. A run that ended in
success has applied its commit: what main had at these paths when the run that
was refused fetched main, and nothing that was merged after. A refusal says
what was so when its run fetched main, and the newest one is the one to go by.
One that has not ended may still, and may not: a run that waits can lose the
one waiting place of the workflow's concurrency group to a later run, and one
that runs can end at a lock. Look again later. One that ended otherwise is
started again, by its id (`gh run rerun ID --repo
github.com/Lore-Hex/quill-router`, or "Re-run all jobs" on its page), where its
commit has this check: its `.github/workflows/infra-apply.yml` runs
`scripts/deploy/check_apply_is_of_main.py`. Started again, it is of the commit
that it was of and by the push that it was by, so a restricted release's own
run is restricted again, by its title, however often it is started. GitHub
starts a run again only for some time after it first ran: one that it starts no
more is as one that was never made, below.

A run of a commit that has this check applies no plan that the check has not
let through, whichever run is started again, and the check lets through only a
run of main's newest commit that changed these paths, or of a later commit that
left them alone. The commit that a refusal named can be an earlier one by the
time a person reads it: where its run is started again and comes to the check,
it is refused in its turn. The run of an earlier push is refused also where its
files at these paths are the same as main's now. A run of a commit that does
not have this check, one from before it or one of a change that took it out,
applies without it, and none of those is started again from this text.

A run that could not read main names no commit. It is started again once main
can be read, where a push started it and its commit itself changed one of these
paths from the commit before it. No other run that could not read main is
started again from this text: the title that restricts a run of a commit that
left these paths alone is that commit's, and not that of the change that it
would apply. A run of a commit that main does not have behind it along first
parents, as after main was moved back, names none either, and applies nothing
while main does not have it: what main has is for a run of main's own, a later
push's that changes these paths or a dispatch by hand, as below.

A list that is empty does not say that the push made no run: GitHub lists a run
some time after its push. Look again later, and start nothing in its place. A
push makes no run where its commit's message tells GitHub to make none (`[skip
ci]`, or another of the forms that GitHub documents for it), and GitHub can
fail to make one. Where none was made, no run of that commit is there to start
again: what main has at these paths is unapplied until a later run of main
applies it, and the run of the next push that changes them is main's own from
then.

A dispatch by hand (`gh workflow run infra-apply.yml --repo
github.com/Lore-Hex/quill-router --ref main -f operation=terraform`) is a run
of main's commit as it is when the dispatch is made. As before this check, the
title of no push restricts it: it applies everything that its commit has at
these paths, a restricted release's change among it, with no check of that
release's. So neither an empty list nor a refusal is by itself a reason for
one. Started again, a dispatch is a dispatch again, and no title restricts it
then either: nothing here says to start one again, and whether to is decided as
making one is.

A restricted release is merged once what was merged before it at these paths is
applied. While an earlier change is not applied, a run of it that comes to this
check after the release is merged is refused, and that change, unless the
release takes it back, can be in the release's plan, where the release's own
check can refuse it: nothing is applied then until a later push that changes
these paths, or a dispatch by hand, applies main, as when a restricted
release's check refuses for any other reason.

A run can also end with nothing applied before its plan is made, because
another apply holds the state's lock or a provider fails. When what stopped it
is over, see whether a run of main as it is now has applied or waits. If none
has, the run that ended so is started again where a push started it and its
commit itself changed one of these paths from the commit before it, and where
that commit has this check: where it makes a plan then, the check lets it
through or refuses it as above. No other run that ended so is started again
from this text.

Updates still need review of the
whole plan. A pull request that changes
one line therefore also reverts every live-only edit made to anything declared
here since the last apply. That is what happened on 2026-09-21: a one-line
change to the WIF allowlist also put `run_remediator = true` back into the
`tr-eu-synthetic-1min` target, which an operator had removed from the live
target on 2026-09-02 to stop a DSQL read bill of about $500 a day. It ran for
27 minutes before the file was corrected.

Two rules follow:

- A resource declared here has ONE owner, this directory. If you change it by
  hand in an emergency, open the pull request that makes the same change here
  within the hour; until it merges, any unrelated infra merge undoes your edit.
  The `input` of the synthetic target used to have a second writer
  (`scripts/deploy/aws_eu_control_plane.sh`, the retired App Runner deploy); it
  now carries the live value forward and decides nothing.
- Prefer a switch that Terraform does not own. To stop the remediator, set
  `TR_REMEDIATOR_MODE=off` on the observer services instead of editing the
  EventBridge target: it refuses scheduled passes as well as the in-process
  loop, and on AWS an ECS release clones the live task definition, so it
  survives deploys. See "Stopping the remediator" in `docs/runbook.md`, which
  also says where that is NOT true (GCP and Azure deploys re-assert their own
  value).

Before merging anything under `infra/**`, read the list of resources in this
directory and ask whether any of them was changed by hand since the last apply.
After the merge, read the apply log's resource list: the expected plan belongs
in the pull request, and anything beyond it is an incident.

## Running Terraform

Terraform 1.6 or newer is required. Authenticate to AWS account `330422590279`
and GCP project `quill-cloud-proxy`, then run from the repository root:

```bash
terraform -chdir=infra fmt -check
terraform -chdir=infra init
terraform -chdir=infra validate
terraform -chdir=infra plan -out=tfplan
terraform -chdir=infra apply tfplan
```

For credential-free structural validation, initialize without the backend:

```bash
terraform -chdir=infra init -backend=false
terraform -chdir=infra validate
```

## After an apply

A metric-absence condition watches only a series it has seen since its policy
was created or last changed. These policies have one:

- `google_monitoring_alert_policy.dns_reconciler_stalled`
  (`dns_reconciler_alerts.tf`), on the metric `dns_reconciler_pass_completed`;
- `google_monitoring_alert_policy.growth_export_stopped`
  (`growth_export_alerts.tf`), on the metric `growth_checkpoint_committed`;
- `google_monitoring_alert_policy.fastpath_fleet_audit_absent`
  (`fastpath_alerts.tf`), on the metric of
  `google_logging_metric.fastpath_fleet_audit_summary`;
- `google_monitoring_alert_policy.fastpath_record_compare_absent`
  (`fastpath_alerts.tf`), on the metric of
  `google_logging_metric.fastpath_record_compare_window`;
- `google_monitoring_alert_policy.fastpath_compared_absent`
  (`fastpath_alerts.tf`), one for settles and one for heartbeats, on the metrics
  of `google_logging_metric.fastpath_compared` across every region in
  `local.fastpath_edge_regions` (the per-region companion,
  `fastpath_answered_uncompared`, uses a PromQL query and needs no prior point
  to arm);
- `google_monitoring_alert_policy.fastpath_cell_check_absent`
  (`fastpath_alerts.tf`), on the metric of
  `google_logging_metric.fastpath_cell_check_ok`.

If the DNS reconciler job, or what another of them watches, is already stalled
when an apply creates or edits its policy, the policy stays silent until the job
writes its first completion line. After any apply that creates or changes that policy
or its metric, confirm the metric has a point newer than the apply, and do not
count on the stall alert until it does. A policy that is switched off
(`enabled = false`: each of `fastpath_compared_absent` unless its route is there
at the weight 100, and `fastpath_cell_check_absent` until us-east4 has a node)
tells no one whatever its metric has: confirm the point after the apply that
switches it on. The commands are the DNS reconciler's;
for another policy put its metric's name in. In Metrics Explorer, look at
`logging.googleapis.com/user/dns_reconciler_pass_completed`. Or, read-only,
with `APPLY_TIME` set to the apply's finish in UTC (for example
`2026-01-01T00:00:00Z`):

```bash
curl -sG -H "Authorization: Bearer $(gcloud auth print-access-token)" \
  https://monitoring.googleapis.com/v3/projects/quill-cloud-proxy/timeSeries \
  --data-urlencode 'filter=metric.type="logging.googleapis.com/user/dns_reconciler_pass_completed"' \
  --data-urlencode "interval.startTime=${APPLY_TIME}" \
  --data-urlencode "interval.endTime=$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
  --data-urlencode view=HEADERS
```

A `timeSeries` entry in the answer means that a policy that is on is armed. An empty answer,
or a 404 for a new metric, means that it is not yet: the metric needs a line
written after the apply, and shows it some minutes late. Look again later. An
empty answer alone does not say that the job has stopped: its own lines do, by
the metric's filter in the log.

## Existing-resource imports (the 2026 adoption apply)

This section describes the first apply, which adopted resources that predated
this root. It does not describe later changes, such as the certificates below,
which create new resources.

At adoption, every declared resource already existed. `imports.tf` uses Terraform's
declarative import blocks, so the first state-writing apply adopts those live
objects instead of creating them. No separate `terraform import` commands are
required. Keep the import blocks until the first apply has completed and the
state is safely stored in GCS.

Before the first apply, inspect the complete plan. It must show no changes
except adding `.github/workflows/infra-apply.yml@refs/heads/main` to the GCP WIF
condition. Any other proposed update, replacement, creation, or destruction
means the configuration does not exactly mirror live state. Fix the Terraform
configuration; do not change the cloud to fit it.

The apply workflow itself needs GCP WIF before it can update the WIF allowlist.
That chicken-and-egg bootstrap is resolved by an operator adding
`infra-apply.yml` once by hand (the operator command is already scripted).

## Workflow identities

Every workflow that reaches Google Cloud exchanges its GitHub token at one
workload identity provider (`gcp_wif.tf`). The provider admits a workflow only
if a tier list names it, on `main` of its repository, and maps the workflow's
tier to `attribute.tier`. Each tier has one service account
(`ci_identities.tf`):

| Tier | Account | Workflows | What the account can do |
|---|---|---|---|
| `prices` | `tr-ci-prices` | `refresh-prices.yml` | Read the secrets that workflow reads, one binding per secret; call Vertex AI publisher models |
| `audit` | `tr-ci-audit` | `typed-audit.yml` | Read the production database, and nothing else |
| `probe` | `tr-ci-probe` | `cloud-security-baseline.yml`, `daily-embeddings-probe.yml`, `mirror-repo.yml` | Twelve read permissions on the project; read the synthetic monitor's key; administer the repository mirror's bucket; read the settings of two buckets |
| `dns` | `enclave-dns-reconciler` | quill-cloud-proxy's `reconcile-enclave-dns.yml` | Compute and Artifact Registry reads and Cloud DNS, bound outside this root |
| `deploy` | `tr-deploy` | every other admitted workflow | Close to a project administrator |

What this holds today:

- Each of the four small accounts accepts its own tier and nothing else, so a
  workflow gets a small account only by being in that account's list.
- `tr-deploy` is not confined yet. Besides the deploy tier it has two bindings
  made by hand, one for the whole of each repository, and through them it
  still accepts every admitted workflow that asks for it. Until they are
  removed, a small-tier workflow stays off the deploy identity only because
  its file asks for its own account, which the tests hold.
  [The runbook](../docs/runbooks/ci-identities.md) has the rollout order and
  the later phase that removes them. From then on a workflow gets the deploy
  identity only when a reviewed change writes it into a deploy list.
- A fifth account, `tr-batch-release`, is reached through the same provider
  by one job of quill-cloud-proxy's `deploy-enclave-gcp.yml`. Its binding
  names the token's subject (that repository's `batch-release` environment),
  not a tier, and is not managed here.

The tier expression names the four small tiers and maps every other admitted
workflow to `deploy`. That default is safe because the condition and the
expression are rendered from the same lists: a workflow in no list is refused
at the token exchange. `tests/test_ci_identities.py` holds the condition's
shape, the lists, the expression, the accounts and each workflow's
`service_account` to each other.

To change it:

- A workflow that newly needs Google Cloud: add its ref to one tier list. In
  the `deploy` list it gets the deploy identity, so the choice of list is the
  review. If it does not deploy and no small tier fits, give it a tier of its
  own, as `typed-audit.yml` has: a list, a line in the tier expression, an
  entry in `github_tier_principal_sets` and in `ci_tier_accounts`, an account
  and what it may read.
- A secret that the price refresh newly reads: add it to
  `ci_prices_secret_ids` in the pull request that adds it to the workflow's
  loop (a test fails when the two differ). Add the secret itself first with
  `scripts/deploy/secrets.sh`: the apply fails on a binding to a secret that
  does not exist.
- A new `gcloud` call in the security baseline scripts: add its permission to
  `ci_probe_project_permissions`. Until it is applied the call is refused, and
  the baseline reports a control it cannot read as drift.

The deploy identity can neither add a custom role nor write the project's IAM
policy. The two custom roles and their project bindings
(`google_project_iam_custom_role.ci_tier`, `google_project_iam_member.ci_tier`)
are therefore applied by an owner, from the branch, before a change to them
merges. The same command makes the three accounts
(`google_service_account.ci_tier`), which the bindings need:

```bash
terraform -chdir=infra apply -target=google_project_iam_member.ci_tier
```

Merge right after it. `main` does not declare these resources until then, so
an apply of `main` in between plans to remove them, fails on the project
bindings and exits 1 after applying everything else. Everything else in
`ci_identities.tf`, and the provider, is applied by the post-merge workflow.

Google limits the attribute condition to 4,096 characters and a mapping
expression to 2,048. In November 2026 they render to 1,975 and 660, and each
workflow adds about 84 to the condition, and to the expression if it is in a
small tier. A plan that would pass a limit fails with that reason.

## Gateway attestation quotas

`gateway_attestation_quotas.tf` files eight quota preferences in project
`quill-cloud-proxy` for `confidentialcomputing.googleapis.com`:
`CreateChallengePerRegionPerProject` and
`VerifyConfidentialSpacePerRegionPerProject` at 1,200 a minute, in each
gateway region. Its switch, `local.gateway_attestation_quotas_enabled`, is
`true`; at `false` the file declares nothing live and a plan shows no change
from it. The deploy identity cannot do the three steps an apply with it on
needs, so an owner does them first.

1. Enable the Cloud Quotas API:

   ```bash
   gcloud services enable cloudquotas.googleapis.com --project=quill-cloud-proxy
   ```

2. Let `tr-deploy` file quota preferences. Creating and updating one needs
   `cloudquotas.quotas.update` on the project; reading one needs
   `cloudquotas.quotas.get`, which `tr-deploy`'s `roles/viewer` already
   carries. No predefined role carries `cloudquotas.quotas.update` with less
   than `roles/cloudquotas.admin`, which adds only that permission to what
   `roles/viewer` gives. The narrowest grant is a custom role with the two
   permissions. `cloudquotas.quotas.update` is not limited to these quotas:
   it also covers the project's other quota preferences, for any service,
   and its quota adjuster settings, all within Cloud Quotas.

   ```bash
   gcloud iam roles create trustedRouterQuotaRequester \
     --project=quill-cloud-proxy \
     --title="TrustedRouter Quota Requester" \
     --description="Reads and updates Cloud Quotas preferences and adjuster settings; nothing outside Cloud Quotas." \
     --permissions=cloudquotas.quotas.get,cloudquotas.quotas.update \
     --stage=GA
   gcloud projects add-iam-policy-binding quill-cloud-proxy \
     --member=serviceAccount:tr-deploy@quill-cloud-proxy.iam.gserviceaccount.com \
     --role=projects/quill-cloud-proxy/roles/trustedRouterQuotaRequester \
     --condition=None
   ```

3. Store the contact address in the secret `tr-quota-contact-email`. Google
   requires one for an increase and may write to it before it decides, so it
   must be a mailbox someone reads: a Google account, not a group, with quota
   update permission on the project (an owner has it). Not a service account,
   which has no mailbox. Store the bare address, in lower case, with no
   spaces or newline around it: no `user:` or `mailto:` prefix, no name or
   angle brackets. IAM keeps members in lower case, and the check below
   compares exactly. This repository is public, so the address is not in
   it; Terraform reads the secret and keeps the value hidden in plans.

   ```bash
   printf '%s' 'mailbox' | gcloud secrets create tr-quota-contact-email \
     --project=quill-cloud-proxy --replication-policy=automatic --data-file=-
   ```

   That is the secret's version 1, the version
   `local.gateway_attestation_quota_contact_version` pins. The file reads
   that version, never `latest`, and so does the apply job's mask
   (`infra/tools/mask_quota_contact.py`), so both always see the same value.

Before turning it on, check the stored address yourself, in your own
terminal: what the plan can check is only its shape. The plan stops, without
quoting it, on anything but one plain address, and on a googlegroups.com
group or a service account. A well-formed address with a typo, a group on a
company domain, or an account without quota update permission passes the
plan. Then the apply fails when Google refuses the preferences, after the
rest of that apply's changes have gone out, and every later apply of this
root fails the same way until the secret or the switch is fixed; or Google
accepts them and writes to the wrong mailbox. The apply job masks the
address in its log, but a refusal still wedges it.

```bash
contact="$(gcloud secrets versions access 1 --secret=tr-quota-contact-email --project=quill-cloud-proxy)"
printf '%q\n' "$contact"
gcloud projects get-iam-policy quill-cloud-proxy \
  --flatten="bindings[].members" \
  --filter="bindings.members=user:${contact}" \
  --format="value(bindings.role)"
```

Read the version the file pins (1 until it is raised). The first command
prints the address, quoted so that a stray space or newline shows: it must
be the one you meant, spelled right, in lower case with nothing around it,
and a mailbox someone reads. The second lists the roles bound to it as
a `user:` member, which a group or a service account never is. One of them
must carry `cloudquotas.quotas.update`: `roles/owner`, `roles/editor`,
`roles/cloudquotas.admin` or the custom role above. An empty list means the
address is not a Google account with its own binding in this project; fix
that, or store another address, before turning the switch on.

Check too that no preference exists yet for these quotas (one filed by hand
in the console would make the creation fail; adopt it with an import block
instead, as the file explains):

```bash
gcloud beta quotas preferences list --project=quill-cloud-proxy
```

Then open a pull request that sets the switch to `true` and `ENABLED` in
`tests/test_gateway_attestation_quotas_terraform.py` to `True` with it. The
pull request's checks validate the root but do not plan it; the post-merge
apply job masks the address, then plans (eight preferences and one read of
the secret) and files the requests. One of the eight was filed by hand on
2026-12-25: `imports.tf` adopts it, while the switch is on, and the first plan
also shows an update of it, since an import reads neither the contact nor the
justification. Afterwards, the same `gcloud beta quotas preferences list`
shows each request's `reconciling`, `grantedValue` and `stateDetail`, and the
plan of this root warns while a decided request was approved below 1,200.

Turned on before the three steps, the apply fails, and so does every later
apply of this root until the switch is off again or the steps are done.

To change the address later, add a version to the secret, check it as above
(reading that version), and raise
`local.gateway_attestation_quota_contact_version` to it in a pull request;
its apply sends the new address. Disable the old version only after that
apply, since until then the plan still reads it.

To turn the requests off after they were filed, an operator plans and
applies the switch set to `false` by hand, before or with the pull request
that sets it. That plan deletes eight preferences (the provider only
forgets them; the approved quotas stay), and infra-apply's plan guard
refuses any deletion, so a pull request merged alone stops every
post-merge apply until the operator's apply is done. The job's log stays
masked throughout: the mask reads the address in every preference in
state, whatever the switch says.

## Cloud Armor policies

`cloud_armor.tf` declares the five live Cloud Armor policies:
`trusted-router-legacy-edge` (on `trusted-router-control-backend`, which serves
`/v1/*` and the key routes), `trusted-router-public-edge` (on
`trusted-router-public-backend`), `trusted-router-internal-edge` (created for
the internal surface split, not attached yet), and `lightning-router-funding`
(on `lightning-router-web`). They were adopted on 2026-10-03 with a plan of
4 imports, 0 to add, 0 to change, 0 to destroy, run as the deploy identity.
The fifth, `token-exchange-not-found-edge`, was created by an owner on
2026-12-12 for New York Token Exchange's 404 relay
(`token-exchange-not-found` in `token_exchange_static.tf`).

The deploy identity, `tr-deploy`, can read security policies and attach them to
backends, but it cannot create or change them. That is deliberate: a
compromised deploy pipeline must not be able to weaken the edge. The
post-merge apply can therefore adopt and verify these policies, but not edit
them. To change a rule:

1. Change `cloud_armor.tf` in a pull request.
2. Before merging, an owner runs `terraform -chdir=infra plan` and `apply`
   from that branch with their own credentials. The plan must show only the
   intended policy change.
3. Merge. The post-merge plan then shows no changes for the policy.

If a policy change merges before an owner applies it, the post-merge apply
fails on the permission check. Apply it as an owner, then rerun the workflow.

The original control/public/internal backend services are not managed here;
the deploy scripts in `scripts/deploy/` own them and their policy attachments.
The fast-path edge and direct us-central1 terminal backend are Terraform
resources and attach `trusted-router-legacy-edge` directly. The terminal
backend also installs the control backend's trusted client-IP overwrite; its
fixed single-NEG membership must not be passed to rollout.sh's regional
reconciler. See [terminal routing](../docs/runbooks/control-terminals-us-central1.md). The `check` blocks at
the end of `cloud_armor.tf` read each backend on every plan and print
"Check block assertion failed" when a backend no longer uses its policy. Read
plan warnings, not only the summary line.

The public key-management docs (`/docs#key-management`) quote the limits of
`trusted-router-legacy-edge` rules 1100 and 1200. Keep them in step with any
change here.

## Control load balancer certificates

`control_lb_certificates.tf` issues one Certificate Manager certificate per
domain for `trusted-router-control-https-proxy`: `trustedrouter.com`,
`allyrouter.com`, `uptimerouter.com`, and every domain in
`token_exchange_certificate_domains.json`. Each certificate covers the domain
and its wildcard and is authorized by a CNAME at `_acme-challenge.<domain>`,
in the domain's Cloud DNS zone or, for the two alias brands, in Route 53. The
CNAME must stay for every renewal.

Adding a Token Exchange domain:

1. Create its Cloud DNS zone with `sites/token-exchange/deploy.py inventory`
   and `dns`. These commands do not change the registrar.
2. At the registrar, set the domain's name servers to the zone's, listed in
   `dns-manifest.json`, and check that a public resolver returns them
   (`dig +short NS <domain> @8.8.8.8`). Certificate Manager only issues once
   the `_acme-challenge` CNAME resolves publicly.
3. Add the domain to `token_exchange_certificate_domains.json` in a pull
   request. `sites/token-exchange/test_exchange.py`, which runs when either
   that list or `sites/token-exchange/` changes, fails while a domain in
   `markets.json` is missing from the list.
4. After the merge, check that the certificate and the domain's two entries in
   the certificate map below reach `ACTIVE`. An entry is `PENDING` while it
   propagates to the load balancer's frontends.

Retiring a domain is a deliberate edit to that list, not a side effect of
removing a market from `markets.json`. The certificate is destroyed before its
CNAME, and the CNAME is left in place if the certificate cannot be destroyed.
The deploy account's `roles/certificatemanager.editor` does not include
deleting certificates or DNS authorizations, so an owner performs that
deletion. A certificate that a certificate map entry still references cannot
be deleted.

`control_lb_certificate_map.tf` puts those certificates in the certificate map
`control`: one entry for each domain, one for `*.<domain>`, and a `PRIMARY`
entry that serves `trustedrouter.com`'s certificate to clients that send no
hostname. The same role does not include deleting maps or map entries either,
so an owner removes the entries of a retired domain before its certificate.

`control_lb_proxy.tf` imports the production proxy,
`trusted-router-control-https-proxy`, and attaches the map. A proxy with a
certificate map ignores its classic certificates. Those stay attached, and
Terraform ignores that list. While the proxy has a map, the scripts that used to
add classic certificates (`sites/token-exchange/deploy.py publish`,
`scripts/deploy/ensure_allyrouter_alias.sh` and quill-cloud-proxy's
`tools/ensure-trustedrouter-control-host-cert.sh`) create and attach none. Each
instead requires every hostname it serves to have an `ACTIVE` map entry with an
`ACTIVE` certificate, and fails otherwise.

To roll back, remove `certificate_map` from the proxy in a pull request and
keep the resource block, whose removal would plan the proxy's deletion. The
proxy then serves its classic certificates, so first check that `ACTIVE` classic
certificates cover every hostname it routes. A domain added after the switch
has only its Certificate Manager certificate. Google's troubleshooting guide
lists an attached certificate map as a cause of `FAILED_NOT_VISIBLE` for classic
managed certificates, so they may stop renewing; the earliest attached one,
`trusted-router-eu-trustedrouter-com-cert`, expires on 2 November 2026. A map
detached by hand is attached again by the next apply of this root.
